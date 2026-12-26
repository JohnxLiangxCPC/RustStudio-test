//! D3D11 readback for explicitly requested software encoding only.

use crate::nv12;
use std::io;
use studio_media::codec::RecordingProfile;
use windows::Graphics::DirectX::Direct3D11::IDirect3DSurface;
use windows::Win32::{
    Graphics::{
        Direct3D11::{
            D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, D3D11_TEXTURE2D_DESC, ID3D11DeviceContext,
            ID3D11Texture2D,
        },
        Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM,
    },
    System::WinRT::Direct3D11::IDirect3DDxgiInterfaceAccess,
};
use windows::core::Interface;
use windows_capture::d3d11::StagingTexture;

struct Mapping<'a>(&'a ID3D11DeviceContext, &'a ID3D11Texture2D);

impl Drop for Mapping<'_> {
    fn drop(&mut self) {
        // SAFETY: created only after a successful Map on this subresource.
        unsafe { self.0.Unmap(self.1, 0) };
    }
}

#[derive(Default)]
pub struct Readback {
    staging: Option<StagingTexture>,
}

impl Readback {
    pub fn convert(&mut self, surface: &IDirect3DSurface, output: &mut [u8]) -> io::Result<()> {
        self.convert_for(RecordingProfile::default(), surface, output)
    }

    pub fn convert_for(
        &mut self,
        profile: RecordingProfile,
        surface: &IDirect3DSurface,
        output: &mut [u8],
    ) -> io::Result<()> {
        if output.len() != profile.nv12_bytes() {
            return Err(io::Error::other(
                "NV12 destination does not match recording profile",
            ));
        }
        let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(io::Error::other)?;
        // SAFETY: use the same D3D11 device and immediate context as the
        // selected surface. Only map the matching single-subresource copy.
        unsafe {
            let texture: ID3D11Texture2D = access.GetInterface().map_err(io::Error::other)?;
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            texture.GetDesc(&mut desc);
            if desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM
                || desc.Width == 0
                || desc.Height == 0
                || desc.ArraySize != 1
                || desc.MipLevels != 1
                || desc.SampleDesc.Count != 1
            {
                return Err(io::Error::other("unexpected WGC texture format"));
            }
            let device = texture.GetDevice().map_err(io::Error::other)?;
            let context = device.GetImmediateContext().map_err(io::Error::other)?;
            if self.staging.is_none() {
                self.staging = Some(
                    StagingTexture::new(&device, desc.Width, desc.Height, desc.Format)
                        .map_err(io::Error::other)?,
                );
            }
            let staging = self.staging.as_ref().unwrap();
            if staging.desc().Width != desc.Width
                || staging.desc().Height != desc.Height
                || staging.texture().GetDevice().map_err(io::Error::other)? != device
            {
                return Err(io::Error::other("source changed during readback"));
            }
            let target = staging.texture();
            context.CopyResource(target, &texture);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            context
                .Map(target, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(io::Error::other)?;
            let _guard = Mapping(&context, target);
            let (width, height) = (desc.Width as usize, desc.Height as usize);
            let stride = mapped.RowPitch as usize;
            if mapped.pData.is_null() || stride < width * 4 {
                return Err(io::Error::other("invalid D3D11 row stride"));
            }
            // Padding need not be initialized. Expose only visible bytes of
            // each row while the texture is mapped and the lease is held.
            nv12::convert(
                profile,
                nv12::Packed::BGRA,
                width,
                height,
                |y| {
                    assert!(y < height);
                    std::slice::from_raw_parts(mapped.pData.cast::<u8>().add(y * stride), width * 4)
                },
                output,
            );
        }
        Ok(())
    }
}
