#import "Encoder.h"

#import <VideoToolbox/VideoToolbox.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <arpa/inet.h>
#import <sys/sysctl.h>

BOOL IOSPYH264Available(void) {
    // VideoToolbox is present on every device we target; the real gate is whether
    // a session can actually be created, which encodeSurface: reports per-frame
    // (returning nil so the caller falls back to MJPEG). Keep this as the single
    // place to add a stricter probe if a future layout ever needs one.
    return YES;
}

@implementation IOSPYH264Encoder {
    VTCompressionSessionRef _session;
    int _w, _h, _fps;
    BOOL _hevc;
    int64_t _pts;          // monotonic frame index for presentation timestamps
}

- (instancetype)initWithHEVC:(BOOL)hevc {
    self = [super init];
    if (self) _hevc = hevc;
    return self;
}

- (void)invalidate {
    if (_session) {
        VTCompressionSessionCompleteFrames(_session, kCMTimeInvalid);
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    }
    _w = _h = _fps = 0;
}

- (void)dealloc {
    [self invalidate];
}

// Best-effort property set. An OS that doesn't know a key just keeps its default
// rather than failing the whole session, which keeps us portable across versions.
- (void)setProp:(CFStringRef)key number:(int)value {
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberIntType, &value);
    VTSessionSetProperty(_session, key, n);
    CFRelease(n);
}

- (void)setProp:(CFStringRef)key real:(double)value {
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberDoubleType, &value);
    VTSessionSetProperty(_session, key, n);
    CFRelease(n);
}

- (BOOL)ensureSessionForWidth:(int)width height:(int)height fps:(int)fps {
    if (_session && _w == width && _h == height && _fps == fps) {
        return YES;
    }
    [self invalidate];
    if (_hevc) {
        // iPhone 6s/SE (iPhone8,*) and earlier have no HEVC hardware encoder.
        // Avoid attempting software encode on these phones.
        char machine[128] = {0};
        size_t machineLen = sizeof(machine);
        if (sysctlbyname("hw.machine", machine, &machineLen, NULL, 0) == 0) {
            NSString *model = [NSString stringWithUTF8String:machine];
            if ([model hasPrefix:@"iPhone"]) {
                int generation = [[model substringFromIndex:6] intValue];
                if (generation > 0 && generation < 9) return NO;
            }
        }
    }

    // Ask the encoder to vend BGRA IOSurface-backed buffers so wrapping the
    // capture surface is zero-copy.
    NSDictionary *srcAttrs = @{
        (id)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA),
        (id)kCVPixelBufferIOSurfacePropertiesKey: @{},
        (id)kCVPixelBufferWidthKey: @(width),
        (id)kCVPixelBufferHeightKey: @(height),
    };

    OSStatus s = VTCompressionSessionCreate(kCFAllocatorDefault, width, height,
                                            _hevc ? kCMVideoCodecType_HEVC : kCMVideoCodecType_H264,
                                            _hevc ? (__bridge CFDictionaryRef)@{@"RequireHardwareAcceleratedVideoEncoder": @YES} : NULL,
                                            (__bridge CFDictionaryRef)srcAttrs, NULL,
                                            NULL, NULL, &_session);
    if (s != noErr || !_session) {
        NSLog(@"[ioscpyhook] VTCompressionSessionCreate failed (%d)", (int)s);
        _session = NULL;
        return NO;
    }

    OSStatus realTime = VTSessionSetProperty(_session, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue);
    OSStatus noReorder = VTSessionSetProperty(_session, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse);
    OSStatus profile = VTSessionSetProperty(_session, kVTCompressionPropertyKey_ProfileLevel,
                         _hevc ? kVTProfileLevel_HEVC_Main_AutoLevel : kVTProfileLevel_H264_Baseline_AutoLevel);
    if (_hevc && (realTime != noErr || noReorder != noErr || profile != noErr)) {
        [self invalidate];
        return NO;
    }

    // Refresh a keyframe at least every few seconds (and bound by frame count) so
    // a host that joins mid-stream recovers quickly.
    [self setProp:kVTCompressionPropertyKey_MaxKeyFrameInterval number:fps * 4];
    [self setProp:kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration real:4.0];
    [self setProp:kVTCompressionPropertyKey_ExpectedFrameRate number:fps];

    // Cap bandwidth well under the MJPEG path; screen content stays far below it.
    int avgBitrate = (_hevc ? 5 : 8) * 1000 * 1000;
    [self setProp:kVTCompressionPropertyKey_AverageBitRate number:avgBitrate];
    int byteCap = (int)((double)avgBitrate / 8.0 * 1.5);
    NSArray *limits = @[ @(byteCap), @(1.0) ]; // bytes per 1-second window
    VTSessionSetProperty(_session, kVTCompressionPropertyKey_DataRateLimits,
                         (__bridge CFArrayRef)limits);

    if (VTCompressionSessionPrepareToEncodeFrames(_session) != noErr && _hevc) {
        [self invalidate];
        return NO;
    }

    _w = width;
    _h = height;
    _fps = fps;
    _pts = 0;
    NSLog(@"[ioscpyhook] %@ session ready %dx%d @%dfps", _hevc ? @"H.265" : @"H.264", width, height, fps);
    return YES;
}

// Append one NAL in AVCC framing (4-byte big-endian length prefix) to dst.
static void appendAVCC(NSMutableData *dst, const uint8_t *nal, size_t len) {
    uint32_t be = htonl((uint32_t)len);
    [dst appendBytes:&be length:4];
    [dst appendBytes:nal length:len];
}

- (NSData *)encodeSurface:(IOSurfaceRef)surface
                    width:(int)width
                   height:(int)height
                      fps:(int)fps
            forceKeyframe:(BOOL)forceKeyframe
                 keyframe:(BOOL *)outKeyframe {
    if (outKeyframe) {
        *outKeyframe = NO;
    }
    if (!surface || width < 2 || height < 2) {
        return nil;
    }
    if (![self ensureSessionForWidth:width height:height fps:fps]) {
        return nil;
    }

    CVPixelBufferRef pixelBuffer = NULL;
    CVReturn cr = CVPixelBufferCreateWithIOSurface(kCFAllocatorDefault, surface, NULL, &pixelBuffer);
    if (cr != kCVReturnSuccess || !pixelBuffer) {
        return nil;
    }

    CMTime pts = CMTimeMake(_pts++, fps);
    NSDictionary *frameProps =
        forceKeyframe ? @{(id)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES} : nil;

    __block NSData *result = nil;
    __block BOOL isKey = NO;
    __block BOOL hardError = NO;

    OSStatus es = VTCompressionSessionEncodeFrameWithOutputHandler(
        _session, pixelBuffer, pts, kCMTimeInvalid, (__bridge CFDictionaryRef)frameProps, NULL,
        ^(OSStatus status, VTEncodeInfoFlags infoFlags, CMSampleBufferRef sample) {
            if (status != noErr) {
                hardError = YES;
                return;
            }
            if (!sample || (infoFlags & kVTEncodeInfo_FrameDropped)) {
                return; // dropped this tick, not an error
            }

            // A sample is a keyframe unless it's explicitly marked not-sync.
            BOOL key = YES;
            CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sample, false);
            if (attachments && CFArrayGetCount(attachments) > 0) {
                CFDictionaryRef d =
                    (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
                CFBooleanRef notSync = NULL;
                if (CFDictionaryGetValueIfPresent(d, kCMSampleAttachmentKey_NotSync,
                                                  (const void **)&notSync) &&
                    notSync && CFBooleanGetValue(notSync)) {
                    key = NO;
                }
            }
            isKey = key;

            NSMutableData *out = [NSMutableData data];

            // On a keyframe, lead with the parameter sets so the stream is
            // self-describing for a host that just connected. If we can't pull all
            // of them, drop this frame (don't mark it a keyframe) so the next one
            // retries rather than shipping a config the host can't decode from.
            if (key) {
                size_t count = 0, appended = 0;
                int nalHeaderLen = 0;
                CMFormatDescriptionRef fmt = CMSampleBufferGetFormatDescription(sample);
                if (fmt &&
                    (_hevc ? CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(
                        fmt, 0, NULL, NULL, &count, &nalHeaderLen)
                           : CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                        fmt, 0, NULL, NULL, &count, &nalHeaderLen)) == noErr && nalHeaderLen == 4) {
                    for (size_t i = 0; i < count; i++) {
                        const uint8_t *ps = NULL;
                        size_t psLen = 0;
                        if ((_hevc ? CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(
                                fmt, i, &ps, &psLen, NULL, NULL)
                               : CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                                fmt, i, &ps, &psLen, NULL, NULL)) == noErr && ps) {
                            appendAVCC(out, ps, psLen);
                            appended++;
                        }
                    }
                }
                if (count < (_hevc ? 3 : 2) || appended != count) {
                    NSLog(@"[ioscpyhook] incomplete %@ parameter sets; retrying keyframe", _hevc ? @"H.265" : @"H.264");
                    isKey = NO;
                    return; // leaves result nil, caller treats it as a dropped tick
                }
            }

            // The sample data is already AVCC (length-prefixed) coming out of
            // VideoToolbox, so copy it across verbatim.
            CMBlockBufferRef bb = CMSampleBufferGetDataBuffer(sample);
            if (bb) {
                size_t total = CMBlockBufferGetDataLength(bb);
                NSMutableData *nalData = [NSMutableData dataWithLength:total];
                if (CMBlockBufferCopyDataBytes(bb, 0, total, nalData.mutableBytes) == noErr) {
                    [out appendData:nalData];
                } else { hardError = YES; return; }
            } else { return; }
            result = out;
        });

    if (es != noErr) {
        CVPixelBufferRelease(pixelBuffer);
        NSLog(@"[ioscpyhook] %@ encode enqueue failed (%d)", _hevc ? @"H.265" : @"H.264", (int)es);
        return nil;
    }

    // Flush so the handler has run and order is preserved before we return. Only
    // then are hardError and result settled.
    VTCompressionSessionCompleteFrames(_session, kCMTimeInvalid);
    CVPixelBufferRelease(pixelBuffer);

    if (hardError) {
        NSLog(@"[ioscpyhook] %@ encode failed", _hevc ? @"H.265" : @"H.264");
        return nil;
    }
    if (outKeyframe) {
        *outKeyframe = isKey;
    }
    // No data this tick is a drop, not a failure. Hand back empty so the caller
    // skips the frame but keeps using H.264.
    return result ?: [NSData data];
}

@end
