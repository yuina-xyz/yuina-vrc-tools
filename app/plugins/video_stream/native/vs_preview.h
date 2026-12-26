/*
 * vs_preview - the preview window of the "video_stream" plugin
 * (doc_v2/standard_plugins/video_stream/behaviour_preview.md).
 *
 * Part of the Yuina VRC tools "video_stream" plugin.
 * Licensed under the GNU General Public License v2.0 or later, like the rest
 * of the plugin.
 *
 * One window, one swap chain, one draw per update:
 *   video layer   : the stream-size NV12 every source already makes, kept as
 *                   our own Y (R8) + UV (R8G8) textures
 *   status layer  : a fixed 1920x1080 premultiplied BGRA image, uploaded only
 *                   when it changes, mipmapped on upload
 * The pixel shader turns Y/UV back into RGB (BT.709 limited), scales it to the
 * window, and lays the status layer over it.
 *
 * Two ways in for the video:
 *   GPU : wgc_pipe.dll copies every NV12 frame it converts into shared
 *         textures (keyed mutex, two sets) and tells us through vsp_sink.
 *         Nothing leaves VRAM. Where the textures cannot be shared there is
 *         no preview of the capture: there is no CPU fallback.
 *   CPU : vsp_submit_nv12() with a pointer to NV12 in main memory - an image
 *         (the standby screen, a still) handed over once when it changes.
 *         At most 60 frames a second are taken.
 *
 * All D3D and window work happens on one thread owned by this library.
 * Every exported function is safe to call from any thread; none of them waits
 * for a frame. Flat C ABI so ctypes can call it (and releases the GIL).
 *
 * THIS FILE IS THE DEFINITION OF vsp_sink, the contract with wgc_pipe.dll.
 */
#ifndef VS_PREVIEW_H
#define VS_PREVIEW_H

#include <stdint.h>

#ifdef VSP_EXPORTS
#define VSP_API __declspec(dllexport)
#else
#define VSP_API __declspec(dllimport)
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* the status layer is always this size (behaviour_preview.md §1.4) */
#define VSP_OVERLAY_W 1920
#define VSP_OVERLAY_H 1080

/* how many CPU frames a second we take at most */
#define VSP_CPU_MAX_FPS 60

#define VSP_OK 0
#define VSP_DROPPED 1 /* vsp_submit_nv12: over the 60 fps limit, not taken */
#define VSP_ERROR (-1)

/* which way the last frame came in */
#define VSP_PATH_NONE 0
#define VSP_PATH_GPU 1
#define VSP_PATH_CPU 2

/* why the capture cannot reach us (vsp_stats.gpu_refused) */
#define VSP_REFUSE_NONE 0
#define VSP_REFUSE_NO_SHARING 1  /* ExtendedResourceSharing is 0, or creating the shared textures failed */
#define VSP_REFUSE_OTHER_GPU 2   /* opening them failed: the capture runs on another adapter */
#define VSP_REFUSE_OPEN_FAILED 3 /* opening them failed for another reason */
#define VSP_REFUSE_NO_DEVICE 4   /* we have no device (yet) */

/* vsp_error() codes */
#define VSP_ERR_NONE 0
#define VSP_ERR_GPU_FAILED 1 /* no device, or it was lost twice: error.player_gpu_failed */

/* ---- the contract with wgc_pipe.dll ---------------------------------- */

/*
 * wgc_pipe.dll (the producer) creates two sets of shared textures - Y as
 * DXGI_FORMAT_R8_UNORM WxH and UV as DXGI_FORMAT_R8G8_UNORM (W/2)x(H/2), with
 * D3D11_RESOURCE_MISC_SHARED_NTHANDLE | D3D11_RESOURCE_MISC_SHARED_KEYEDMUTEX -
 * and hands their NT handles to open(). Both sides use key 0 only, as a plain
 * lock. The producer never waits for it (timeout 0) and writes the set the
 * preview did not read last; the preview holds it only while it issues two
 * CopyResource calls.
 *
 * Every function is called on the producer's capture thread. The producer
 * guarantees that no call is in flight once it has been told to forget the
 * sink (wgcp_set_preview_sink(ctx, NULL) returns), so the owner may destroy
 * the preview after that.
 */
typedef struct vsp_sink {
    void *user;

    /* handles[0..3] = Y0, UV0, Y1, UV1. The callee duplicates what it keeps;
     * the producer closes its own handles after the call. adapter_luid is the
     * producer's adapter (LUID as LowPart | HighPart << 32); textures cannot be
     * opened on another adapter. Returns 1 when the textures are usable here,
     * 0 when they are not (the callee records why in gpu_refused). */
    int32_t (*open)(void *user, int32_t width, int32_t height, void *const handles[4], int64_t adapter_luid);

    /* Tells the preview that sharing is impossible on the producer's side
     * (reason = VSP_REFUSE_*); no capture frames will come. */
    void (*refuse)(void *user, int32_t reason);

    /* The set the preview copied last (0 / 1), or -1 before the first. */
    int32_t (*last_read)(void *user);

    /* A new frame is in `set`. The producer has released the keyed mutex. */
    void (*published)(void *user, int32_t set, int64_t frame_index, int64_t qpc);

    /* Counts a frame the producer could not share because both sets were busy. */
    void (*busy)(void *user);
} vsp_sink;

/* ---- counters (behaviour_preview.md §3) ------------------------------ */

typedef struct vsp_stats {
    int32_t path;          /* VSP_PATH_* of the last frame drawn          */
    int32_t gpu_refused;   /* VSP_REFUSE_*                                 */
    int64_t gpu_frames;    /* frames announced through the GPU way         */
    int64_t cpu_frames;    /* frames taken by vsp_submit_nv12              */
    int64_t presents;      /* Present calls                                */
    int64_t presents_new;  /* ... of which showed a new frame              */
    int64_t drop_stale;    /* replaced by a newer one before we drew it    */
    int64_t drop_limit;    /* over VSP_CPU_MAX_FPS                         */
    int64_t drop_busy;     /* the producer found both shared sets busy     */
    int64_t lock_timeouts; /* our AcquireSync gave up (2 ms)               */
    double lock_wait_avg_ms;
    double lock_wait_max_ms;
    double present_max_ms;
    int32_t frame_w, frame_h;   /* the video we hold                       */
    int32_t window_w, window_h; /* the swap chain                          */
    int32_t overlay_on;         /* a status layer is set                   */
    int32_t _pad;
    int64_t overlay_uploads;
    int64_t device_resets;
    int64_t frame_resets;       /* our Y/UV rebuilt for a new size         */
} vsp_stats;

/* ---- API --------------------------------------------------------------- */

typedef struct vsp_ctx vsp_ctx;

/* Starts the thread and creates the (hidden, off-screen, disabled) window.
 * The D3D device is made on first attach, on the adapter of the parent's monitor. */
VSP_API vsp_ctx *vsp_create(char *errbuf, int32_t errlen);
VSP_API void vsp_destroy(vsp_ctx *ctx);

/* Window placement, all in the parent's client coordinates, physical pixels. */
VSP_API void vsp_attach(vsp_ctx *ctx, uint64_t parent_hwnd);
VSP_API void vsp_place(vsp_ctx *ctx, int32_t left, int32_t top, int32_t right, int32_t bottom,
                       int32_t clip_left, int32_t clip_top, int32_t clip_right, int32_t clip_bottom);
VSP_API void vsp_show(vsp_ctx *ctx, int32_t shown);
VSP_API uint64_t vsp_hwnd(vsp_ctx *ctx);

/* CPU way, for images. NV12, Y plane (height rows of `stride` bytes) then UV (height/2 rows).
 * Returns VSP_OK, VSP_DROPPED (rate limit) or VSP_ERROR. */
VSP_API int32_t vsp_submit_nv12(vsp_ctx *ctx, const uint8_t *nv12, int32_t width, int32_t height, int32_t stride);

/* GPU way: the sink to hand to wgcp_set_preview_sink(). Lives as long as ctx. */
VSP_API const vsp_sink *vsp_gpu_sink(vsp_ctx *ctx);

/* Forget the frame we hold (the next draw shows the backdrop). */
VSP_API void vsp_clear_frame(vsp_ctx *ctx);

/* Status layer: VSP_OVERLAY_W x VSP_OVERLAY_H, premultiplied BGRA. */
VSP_API void vsp_set_overlay(vsp_ctx *ctx, const uint8_t *bgra, int32_t stride);
VSP_API void vsp_update_overlay(vsp_ctx *ctx, const uint8_t *bgra, int32_t stride,
                                int32_t x, int32_t y, int32_t w, int32_t h);
VSP_API void vsp_clear_overlay(vsp_ctx *ctx);

VSP_API void vsp_get_stats(vsp_ctx *ctx, vsp_stats *out);
/* Count again from zero (the status view's reset). What describes the current
   state rather than a count (path, gpu_refused, sizes, overlay_on) is kept. */
VSP_API void vsp_reset_stats(vsp_ctx *ctx);
VSP_API int32_t vsp_adapter_name(vsp_ctx *ctx, char *buf, int32_t len);
/* VSP_ERR_*; the detail goes to buf */
VSP_API int32_t vsp_error(vsp_ctx *ctx, char *buf, int32_t len);

#ifdef __cplusplus
}
#endif
#endif /* VS_PREVIEW_H */
