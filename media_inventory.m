// Standalone build-host check. Does not create a capture session or open a connection.
#import <AudioToolbox/AudioToolbox.h>
#import <Foundation/Foundation.h>
#import <VideoToolbox/VideoToolbox.h>

static NSArray *h264Encoders(void) {
    CFArrayRef entries = NULL;
    OSStatus status = VTCopyVideoEncoderList(NULL, &entries);
    if (status || !entries) {
        fprintf(stderr, "VTCopyVideoEncoderList failed (%d)\n", (int)status);
        return nil;
    }
    NSMutableArray *encoders = [NSMutableArray array];
    for (NSDictionary *item in CFBridgingRelease(entries)) {
        NSNumber *codec = item[(__bridge NSString *)kVTVideoEncoderList_CodecType];
        if (codec.unsignedIntValue != kCMVideoCodecType_H264) continue;
        NSString *identifier = item[(__bridge NSString *)kVTVideoEncoderList_EncoderID];
        NSNumber *hardware = item[(__bridge NSString *)kVTVideoEncoderList_IsHardwareAccelerated];
        if (!identifier.length) {
            fprintf(stderr, "Missing H.264 encoder identifier\n");
            return nil;
        }
        [encoders addObject:@{@"id": identifier,
                              @"hardware": hardware ? @(hardware.boolValue) : (id)NSNull.null}];
    }
    return encoders;
}

static NSNumber *hasAAC(void) {
    const AudioFormatPropertyID property = kAudioFormatProperty_EncodeFormatIDs;
    UInt32 bytes = 0;
    OSStatus status = AudioFormatGetPropertyInfo(property, 0, NULL, &bytes);
    if (status || !bytes || bytes % sizeof(AudioFormatID)) {
        fprintf(stderr, "Invalid audio format list size (%d)\n", (int)status);
        return nil;
    }
    NSMutableData *buffer = [NSMutableData dataWithLength:bytes];
    status = AudioFormatGetProperty(property, 0, NULL, &bytes, buffer.mutableBytes);
    if (status || bytes > buffer.length || bytes % sizeof(AudioFormatID)) {
        fprintf(stderr, "Invalid audio format list (%d)\n", (int)status);
        return nil;
    }
    const AudioFormatID *formats = buffer.bytes;
    for (size_t i = 0; i < bytes / sizeof(*formats); i++) {
        if (formats[i] == kAudioFormatMPEG4AAC) return @YES;
    }
    return @NO;
}

int main(void) {
    @autoreleasepool {
        NSMutableDictionary *frameworks = [NSMutableDictionary dictionary];
        for (NSString *name in @[@"ScreenCaptureKit", @"CoreMedia", @"CoreVideo", @"CoreAudio",
                                  @"VideoToolbox", @"AudioToolbox", @"Network"]) {
            NSString *path = [NSString stringWithFormat:@"/System/Library/Frameworks/%@.framework", name];
            NSBundle *bundle = [NSBundle bundleWithPath:path];
            NSString *version = bundle.infoDictionary[@"CFBundleVersion"];
            if (!version.length || !bundle.bundleIdentifier.length) {
                fprintf(stderr, "Missing metadata for %s\n", name.UTF8String);
                return 1;
            }
            frameworks[name] = @{@"id": bundle.bundleIdentifier, @"version": version};
        }
        NSArray *h264 = h264Encoders();
        NSNumber *aac = hasAAC();
        if (!h264 || !aac) return 1;
#if defined(__arm64__)
        NSString *arch = @"arm64";
#elif defined(__x86_64__)
        NSString *arch = @"x86_64";
#else
#error Unsupported architecture
#endif
        NSDictionary *report = @{
            @"os": NSProcessInfo.processInfo.operatingSystemVersionString,
            @"architecture": arch,
            @"sdk": @(__MAC_OS_X_VERSION_MAX_ALLOWED),
            @"deployment": @(__MAC_OS_X_VERSION_MIN_REQUIRED),
            @"frameworks": frameworks, @"h264": h264, @"aac": aac
        };
        NSError *error = nil;
        NSData *json = [NSJSONSerialization dataWithJSONObject:report options:NSJSONWritingSortedKeys error:&error];
        if (!json) {
            fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
            return 1;
        }
        fwrite(json.bytes, 1, json.length, stdout);
        putchar('\n');
        return h264.count && aac.boolValue ? 0 : 2;
    }
}
