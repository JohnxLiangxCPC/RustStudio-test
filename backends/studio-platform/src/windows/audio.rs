//! Shared-mode WASAPI input. Create, poll and drop each input on one MTA
//! worker. The selected endpoint remains fixed until this input is dropped.

mod failure;
mod pin;
use super::apartment::Apartment;
pub use pin::MicrophonePin;
use std::{io, ptr};
use studio_media::{SAMPLE_RATE, Stereo};
use windows::Win32::Media::{Audio::*, Multimedia::WAVE_FORMAT_IEEE_FLOAT};
use windows::Win32::System::Com::{CLSCTX_ALL, CoCreateInstance};

#[derive(Clone, Copy, Debug)]
pub enum Endpoint {
    System,
    Microphone,
}

pub struct Packet<'a> {
    pub first_sample: u64,
    pub samples: &'a [Stereo],
    pub discontinuity: bool,
}

pub struct Input {
    stopped: bool,
    fixed_microphone: bool,
    endpoint: Endpoint,
    capture: IAudioCaptureClient,
    client: IAudioClient,
    buffer: Box<[Stereo]>,
    // COM interfaces above must be released before this guard.
    _apartment: Apartment,
}

impl Input {
    pub fn open(endpoint: Endpoint) -> io::Result<Self> {
        Self::open_endpoint(endpoint, None)
            .map_err(|error| failure::context(endpoint, "opening", error))
    }

    /// Select the default microphone once. Subsequent opens with this pin
    /// fail if that exact endpoint is unavailable.
    pub fn open_fixed_microphone(pin: &MicrophonePin) -> io::Result<Self> {
        Self::open_endpoint(Endpoint::Microphone, Some(pin)).map_err(|error| {
            failure::capture(Endpoint::Microphone, "opening fixed", pin.is_bound(), error)
        })
    }

    fn open_endpoint(endpoint: Endpoint, pin: Option<&MicrophonePin>) -> io::Result<Self> {
        let apartment = Apartment::enter()?;
        let (flow, flags) = match endpoint {
            Endpoint::System => (eRender, AUDCLNT_STREAMFLAGS_LOOPBACK),
            Endpoint::Microphone => (eCapture, 0),
        };
        let format = WAVEFORMATEX {
            wFormatTag: WAVE_FORMAT_IEEE_FLOAT as u16,
            nChannels: 2,
            nSamplesPerSec: SAMPLE_RATE,
            nAvgBytesPerSec: SAMPLE_RATE * 8,
            nBlockAlign: 8,
            wBitsPerSample: 32,
            cbSize: 0,
        };
        // SAFETY: COM is initialized on this thread. All interface types match
        // their requested services and the format is live through Initialize.
        unsafe {
            let devices: IMMDeviceEnumerator =
                CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
                    .map_err(io::Error::other)?;
            let device = match pin {
                Some(pin) => pin.device(&devices)?,
                None => devices
                    .GetDefaultAudioEndpoint(flow, eConsole)
                    .map_err(io::Error::other)?,
            };
            let client: IAudioClient = device
                .Activate(CLSCTX_ALL, None)
                .map_err(io::Error::other)?;
            client
                .Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    flags
                        | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
                        | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
                    1_000_000,
                    0,
                    &format,
                    None,
                )
                .map_err(io::Error::other)?;
            let frames = client.GetBufferSize().map_err(io::Error::other)?;
            if frames == 0 || frames > SAMPLE_RATE / 5 {
                return Err(io::Error::other("WASAPI buffer outside 1–200 ms capacity"));
            }
            let capture = client.GetService().map_err(io::Error::other)?;
            let buffer = vec![[0.0; 2]; frames as usize].into_boxed_slice();
            client.Start().map_err(io::Error::other)?;
            Ok(Self {
                stopped: false,
                fixed_microphone: pin.is_some(),
                endpoint,
                capture,
                client,
                buffer,
                _apartment: apartment,
            })
        }
    }

    /// Read at most one device packet. Never retain an OS buffer across calls.
    pub fn poll(&mut self) -> io::Result<Option<Packet<'_>>> {
        if self.stopped {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "WASAPI input has stopped",
            ));
        }
        let endpoint = self.endpoint;
        let fixed = self.fixed_microphone;
        self.read_packet()
            .map_err(|error| failure::capture(endpoint, "reading", fixed, error))
    }

    fn read_packet(&mut self) -> io::Result<Option<Packet<'_>>> {
        let mut data = ptr::null_mut();
        let (mut frames, mut flags, mut qpc) = (0, 0, 0);
        // SAFETY: This thread exclusively owns the capture client. The output
        // pointers remain valid for GetBuffer. A non-empty packet is released
        // exactly once, even if validation fails.
        unsafe {
            if self.capture.GetNextPacketSize().map_err(io::Error::other)? == 0 {
                return Ok(None);
            }
            self.capture
                .GetBuffer(&mut data, &mut frames, &mut flags, None, Some(&mut qpc))
                .map_err(io::Error::other)?;
        }
        if frames == 0 {
            return Ok(None);
        }
        let count = frames as usize;
        let silent = flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0;
        let valid = count <= self.buffer.len()
            && (silent || !data.is_null())
            && flags & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR.0 as u32 == 0;
        if valid {
            if silent {
                self.buffer[..count].fill([0.0; 2]);
            } else {
                // SAFETY: The initialized format is stereo f32. GetBuffer
                // provides frames * 8 bytes until ReleaseBuffer. Copy bytes
                // into disjoint, aligned storage before reading as floats.
                unsafe {
                    ptr::copy_nonoverlapping(data, self.buffer.as_mut_ptr().cast::<u8>(), count * 8)
                };
            }
        }
        // SAFETY: No access to data occurs after the matching release.
        unsafe { self.capture.ReleaseBuffer(frames) }.map_err(io::Error::other)?;
        if !valid {
            return Err(io::Error::other("invalid WASAPI buffer or timestamp"));
        }
        // WASAPI reports QPC in 100 ns units for both endpoints.
        let first_sample = (u128::from(qpc) * u128::from(SAMPLE_RATE) / 10_000_000) as u64;
        Ok(Some(Packet {
            first_sample,
            samples: &self.buffer[..count],
            discontinuity: flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY.0 as u32 != 0,
        }))
    }

    /// Stop at most once, including when explicit teardown returns an error.
    pub fn stop(&mut self) -> io::Result<()> {
        if std::mem::replace(&mut self.stopped, true) {
            return Ok(());
        }
        // SAFETY: Start succeeded and the owning COM apartment is still live.
        unsafe { self.client.Stop() }
            .map_err(|error| failure::context(self.endpoint, "stopping", io::Error::other(error)))
    }
}

impl Drop for Input {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}
