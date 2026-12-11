// Optional FFmpeg C API backend, ABI 2. Independent from PyAV's private ABI.
// Hardware frames currently transfer to CPU for RGB snapshots and compatibility.
#include <cstdint>
#include <cstring>
#include <new>
#include <cerrno>
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/hwcontext.h>
#include <libavutil/error.h>
#include <libavutil/pixfmt.h>
#include <libavutil/imgutils.h>
#include <libavutil/mem.h>
#include <libswscale/swscale.h>
}
#define API extern "C" __declspec(dllexport)
namespace {
struct Decoder {
    AVCodecContext* ctx=nullptr;
    AVFrame* frame=nullptr;
    AVFrame* cpu=nullptr;
    AVFrame* latest=nullptr;
    AVPacket* pkt=nullptr;
    SwsContext* sws=nullptr;
    AVPixelFormat hwfmt=AV_PIX_FMT_NONE;
    bool hw=false;
    uint8_t* rgb=nullptr;
    unsigned capacity=0;
    int w=0,h=0;
    ~Decoder(){avcodec_free_context(&ctx);av_frame_free(&frame);av_frame_free(&cpu);av_frame_free(&latest);av_packet_free(&pkt);sws_freeContext(sws);av_free(rgb);}
    static AVPixelFormat choose(AVCodecContext* c,const AVPixelFormat* formats){
        auto* d=static_cast<Decoder*>(c->opaque);
        for(auto* f=formats;*f!=AV_PIX_FMT_NONE;++f) if(*f==d->hwfmt)return *f;
        return AV_PIX_FMT_NONE; // do not report hardware when it was not selected
    }
    int init(const char* backend, bool relaxed, AVCodecID codec_id){
        auto* codec=avcodec_find_decoder(codec_id);if(!codec)return AVERROR_DECODER_NOT_FOUND;
        ctx=avcodec_alloc_context3(codec);frame=av_frame_alloc();cpu=av_frame_alloc();pkt=av_packet_alloc();latest=av_frame_alloc();
        if(!ctx||!frame||!cpu||!pkt||!latest)return AVERROR(ENOMEM);
        ctx->thread_count=1;ctx->thread_type=FF_THREAD_SLICE;
        if(codec_id==AV_CODEC_ID_HEVC) ctx->flags |= AV_CODEC_FLAG_LOW_DELAY;
        if(relaxed && std::strcmp(backend,"d3d11va")==0) ctx->hwaccel_flags |= AV_HWACCEL_FLAG_ALLOW_PROFILE_MISMATCH;
        if(std::strcmp(backend,"cpu")!=0){
            auto type=av_hwdevice_find_type_by_name(backend);if(type==AV_HWDEVICE_TYPE_NONE)return AVERROR(ENOSYS);
            for(int i=0;;++i){auto* cfg=avcodec_get_hw_config(codec,i);if(!cfg)break;
                if((cfg->methods&AV_CODEC_HW_CONFIG_METHOD_HW_DEVICE_CTX)&&cfg->device_type==type){hwfmt=cfg->pix_fmt;break;}}
            if(hwfmt==AV_PIX_FMT_NONE)return AVERROR(ENOSYS);
            int ret=av_hwdevice_ctx_create(&ctx->hw_device_ctx,type,nullptr,nullptr,0);if(ret<0)return ret;
            ctx->opaque=this;ctx->get_format=choose;hw=true;ctx->thread_type=0;
        }
        return avcodec_open2(ctx,codec,nullptr);
    }
    int output(){
        AVFrame* f=latest;
        if(!latest->buf[0])return AVERROR(EINVAL);
        if(hw){if(latest->format!=hwfmt)return AVERROR(EINVAL);av_frame_unref(cpu);
            int ret=av_hwframe_transfer_data(cpu,latest,0);if(ret<0)return ret;f=cpu;}
        if(f->width<1||f->height<1||f->width>4096||f->height>4096)return AVERROR(EINVAL);
        w=f->width;h=f->height;
        // swscale's SIMD implementations may write padding beyond a row; align each row.
        int stride=(w*3+31)&~31;
        unsigned need=static_cast<unsigned>(stride)*h+64;
        av_fast_malloc(&rgb,&capacity,need);if(!rgb)return AVERROR(ENOMEM);
        sws=sws_getCachedContext(sws,w,h,static_cast<AVPixelFormat>(f->format),w,h,AV_PIX_FMT_RGB24,SWS_BILINEAR,nullptr,nullptr,nullptr);
        if(!sws)return AVERROR(ENOMEM);
        uint8_t* dest[4]={rgb,nullptr,nullptr,nullptr};int strides[4]={stride,0,0,0};
        if(sws_scale(sws,f->data,f->linesize,0,h,dest,strides)!=h)return AVERROR(EINVAL);
        return 0;
    }
};
}

API int iosone_decoder_abi(){return 2;}
API int iosone_decoder_supports_codec(const char* backend,int codec){
    if(!backend)return 0;
    if(codec!=264 && codec!=265)return 0;
    auto* decoder=avcodec_find_decoder(codec==265?AV_CODEC_ID_HEVC:AV_CODEC_ID_H264);if(!decoder)return 0;
    if(std::strcmp(backend,"cpu")==0)return 1;
    auto type=av_hwdevice_find_type_by_name(backend);if(type==AV_HWDEVICE_TYPE_NONE)return 0;
    for(int i=0;;++i){auto* cfg=avcodec_get_hw_config(decoder,i);if(!cfg)break;
        if((cfg->methods&AV_CODEC_HW_CONFIG_METHOD_HW_DEVICE_CTX)&&cfg->device_type==type)return 1;}
    return 0;
}
API int iosone_decoder_supports(const char* backend){return iosone_decoder_supports_codec(backend,264);}
API void* iosone_decoder_create_codec(const char* backend,int relaxed,int codec,int* error){
    if(!backend||(codec!=264&&codec!=265)){if(error)*error=AVERROR(EINVAL);return nullptr;}
    auto* d=new(std::nothrow) Decoder();if(!d){if(error)*error=AVERROR(ENOMEM);return nullptr;}
    int ret=d->init(backend,codec==264 && relaxed!=0,codec==265?AV_CODEC_ID_HEVC:AV_CODEC_ID_H264);if(error)*error=ret;if(ret<0){delete d;return nullptr;}return d;
}
API void* iosone_decoder_create(const char* backend,int relaxed,int* error){return iosone_decoder_create_codec(backend,relaxed,264,error);}
API void iosone_decoder_destroy(void* p){delete static_cast<Decoder*>(p);}
API void iosone_decoder_flush(void* p){
    auto* d=static_cast<Decoder*>(p);if(!d)return;
    avcodec_flush_buffers(d->ctx);av_frame_unref(d->frame);av_frame_unref(d->latest);av_frame_unref(d->cpu);av_packet_unref(d->pkt);
}
API int iosone_decoder_error(int code,char* out,int len){
    if(!out||len<1)return AVERROR(EINVAL);return av_strerror(code,out,static_cast<size_t>(len));
}
API int iosone_decoder_feed(void* p,const uint8_t* data,int len){
    auto* d=static_cast<Decoder*>(p);if(!d||!data||len<1||len>32*1024*1024)return AVERROR(EINVAL);
    av_packet_unref(d->pkt);int ret=av_new_packet(d->pkt,len);if(ret<0)return ret;
    std::memcpy(d->pkt->data,data,len);ret=avcodec_send_packet(d->ctx,d->pkt);av_packet_unref(d->pkt);if(ret<0)return ret;
    bool got=false;
    for(;;){ret=avcodec_receive_frame(d->ctx,d->frame);if(ret==AVERROR(EAGAIN)||ret==AVERROR_EOF)break;if(ret<0)return ret;
        if(d->hw && d->frame->format!=d->hwfmt){av_frame_unref(d->frame);return AVERROR(EINVAL);}
        av_frame_unref(d->latest);av_frame_move_ref(d->latest,d->frame);got=true;}
    return got?1:0;
}
API int iosone_decoder_rgb(void* p,const uint8_t** rgb,int* w,int* h,int* stride){
    auto* d=static_cast<Decoder*>(p);if(!d||!rgb||!w||!h||!stride)return AVERROR(EINVAL);
    int ret=d->output();if(ret<0)return ret;
    *rgb=d->rgb;*w=d->w;*h=d->h;*stride=(d->w*3+31)&~31;return 1;
}
