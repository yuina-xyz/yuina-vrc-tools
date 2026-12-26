/*
 * wgc_pipe - Windows Graphics Capture -> D3D11 shader scale/convert -> paced readback
 *
 * Part of the Yuina VRC tools "video_stream" plugin.
 * Licensed under the GNU General Public License v2.0 or later: get_client_box()
 * in wgc_pipe.cpp is adapted from OBS Studio (libobs-winrt/winrt-capture.cpp).
 *
 * doc_v2/standard_plugins/video_stream/behaviour_capture.md is the spec.
 *
 *   WGC (GraphicsCaptureSession.MinUpdateInterval caps the rate)
 *     -> every frame: one area-filtered scale + NV12 pass per output, into one
 *        of Pacer::kSets texture sets, stamped with the WGC timestamp
 *          -> output 0 is also copied into shared textures for the preview
 *             (wgcp_set_preview_sink), still in VRAM
 *     -> once per stream tick the transfer role asks for a frame
 *        (wgcp_read_tick); pacer.h picks the set, only that one is read back
 *
 * Flat C ABI on purpose: ctypes can call it with no extension module, and
 * ctypes.CDLL releases the GIL around every call, so the reads may block.
 */
#ifndef WGC_PIPE_H
#define WGC_PIPE_H

#include <stdint.h>

#ifdef WGCP_EXPORTS
#define WGCP_API __declspec(dllexport)
#else
#define WGCP_API __declspec(dllimport)
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* ---- constants ------------------------------------------------------- */

#define WGCP_MAX_STREAMS 8
#define WGCP_MAX_SLOTS   8

/* pixel formats delivered to the caller */
#define WGCP_FMT_NV12 0 /* Y plane (h rows) immediately followed by UV plane (h/2 rows) */
#define WGCP_FMT_BGRA 1 /* B,G,R,A bytes */

/* capture target kind */
#define WGCP_TARGET_MONITOR 0 /* target = HMONITOR */
#define WGCP_TARGET_WINDOW  1 /* target = HWND     */

/* how the source is fitted into the output rectangle */
#define WGCP_FIT_PAD     0 /* scale to fit, leave the clear colour in the margins */
#define WGCP_FIT_CROP    1 /* scale to fill, throw the overflow away              */
#define WGCP_FIT_STRETCH 2 /* ignore the aspect ratio                             */

/* color range for NV12 streams */
#define WGCP_RANGE_LIMITED 0 /* BT.709 studio swing, 16-235 / 16-240 (NVENC default) */
#define WGCP_RANGE_FULL    1 /* BT.709 full swing, 0-255 */

/* how the preview (vs_preview.dll) gets output 0, see wgcp_set_preview_sink */
#define WGCP_PREVIEW_NONE 0 /* no preview, or the textures cannot be shared */
#define WGCP_PREVIEW_GPU  1 /* shared textures, the frame never leaves VRAM */

/* return codes */
#define WGCP_OK       0
#define WGCP_TIMEOUT  1
#define WGCP_STOPPED  2
#define WGCP_CLOSED   3 /* the capture source is gone: window closed, monitor unplugged */
#define WGCP_REPEAT   4 /* wgcp_read_tick: nothing new for this tick, send the last one again */
#define WGCP_ERROR   (-1)

/* ---- configuration --------------------------------------------------- */

typedef struct wgcp_stream_desc {
    int32_t width;      /* output width  (even) */
    int32_t height;     /* output height (even) */
    int32_t format;     /* WGCP_FMT_*           */
    int32_t ring_slots; /* frames the caller may hold at once + 1, 2..WGCP_MAX_SLOTS; 3 is plenty */
    int32_t fps;        /* the stream ticks wgcp_read_tick() is called at; 0 = 60 */
    int32_t _pad;
} wgcp_stream_desc;

typedef struct wgcp_config {
    int32_t target_kind;     /* WGCP_TARGET_*                                     */
    uint64_t target;         /* HMONITOR or HWND, as an integer                   */
    int32_t capture_cursor;  /* draw the mouse cursor into the frame              */
    int32_t draw_border;     /* draw the yellow capture border (Win11 can hide it) */
    int32_t fit;             /* WGCP_FIT_*                                        */
    int32_t crop_client_area;/* windows only: client area only, even with no rect  */
    /* Sub-rectangle of the source to capture, in client-area pixels (windows) or
     * monitor pixels. All zeroes means the whole window (the DWM frame bounds,
     * title bar included; the client area if crop_client_area) / monitor.
     * wgcp_set_src_rect() replaces it while the capture runs. */
    int32_t src_rect[4];     /* x, y, w, h                                        */
    /* The ceiling on the capture rate: GraphicsCaptureSession.MinUpdateInterval.
     * Despite the name it bounds the rate from above - frames closer together
     * than this are not delivered. Where Windows lacks the property the same
     * ceiling is applied by skipping early frames. 0 = no ceiling. */
    int64_t min_update_interval_ns;
    int32_t color_range;     /* WGCP_RANGE_*                                      */
    int32_t num_streams;
    wgcp_stream_desc streams[WGCP_MAX_STREAMS];
} wgcp_config;

/* ---- a frame handed to the caller ------------------------------------ */

typedef struct wgcp_frame {
    void*   data;        /* pointer into a ring slot, valid until wgcp_release   */
    int32_t size;        /* bytes                                                */
    int32_t width;
    int32_t height;
    int32_t stride;      /* bytes per row (Y row for NV12, BGRA row otherwise)    */
    int32_t format;
    int32_t slot;        /* pass back to wgcp_release                            */
    int64_t frame_index; /* capture counter, monotonically increasing            */
    int64_t ts;          /* WGC SystemRelativeTime, as a QueryPerformanceCounter value */
    int64_t arrived;     /* QueryPerformanceCounter when it was converted        */
} wgcp_frame;

/* ---- counters -------------------------------------------------------- */

typedef struct wgcp_stats {
    int64_t frames_arrived;   /* WGC callbacks entered                            */
    int64_t frames_rendered;  /* converted (every frame that got through)          */
    int64_t frames_capped;    /* skipped by our own rate ceiling (no MinUpdateInterval) */
    int64_t readback_waits;   /* reads that had to wait for the GPU                */
    int64_t readback_failed;  /* reads that gave up (device trouble)               */
    int32_t src_width;
    int32_t src_height;
    int32_t min_update;       /* 1: the session's MinUpdateInterval is the ceiling */
    int32_t preview_mode;     /* WGCP_PREVIEW_*                                   */
    int64_t preview_shared;   /* frames copied into a shared set                  */
    int64_t preview_busy;     /* frames not shared: both sets were busy           */
    /* per output, the pacer (pacer.h) */
    int64_t ticks[WGCP_MAX_STREAMS];
    int64_t sent[WGCP_MAX_STREAMS];     /* ticks that got a new frame              */
    int64_t repeats[WGCP_MAX_STREAMS];  /* ticks with nothing new                  */
    int64_t skipped[WGCP_MAX_STREAMS];  /* converted frames that never went out    */
    int64_t forced[WGCP_MAX_STREAMS];   /* sent because it had waited a whole tick */
    int64_t moves[WGCP_MAX_STREAMS];    /* delay moved inside a gap (free)         */
    int64_t jumps[WGCP_MAX_STREAMS];    /* delay jumped over a frame phase          */
    int64_t delay_us[WGCP_MAX_STREAMS];
    int64_t lat_min_us[WGCP_MAX_STREAMS]; /* timestamp -> converted, recent frames */
    int64_t lat_max_us[WGCP_MAX_STREAMS];
    int64_t read_max_us[WGCP_MAX_STREAMS]; /* longest readback (copy + map + copy out) */
    int64_t restamped[WGCP_MAX_STREAMS];   /* timestamps moved to the next vsync (pacer.h) */
    int64_t smoothed[WGCP_MAX_STREAMS];    /* timestamps moved onto the source's even step (pacer.h) */
    int64_t step_us[WGCP_MAX_STREAMS];     /* that step, 0 while the source does not fit one */
} wgcp_stats;

/* ---- API ------------------------------------------------------------- */

typedef struct wgcp_ctx wgcp_ctx;
struct vsp_sink; /* vs_preview.h */

/* Must be called before creating any window, ideally first thing in the process. */
WGCP_API int32_t wgcp_set_dpi_aware(void);

/* Is Windows Graphics Capture available on this machine? */
WGCP_API int32_t wgcp_is_supported(void);

/* Creates the capture graph but does not start it. errbuf gets a message on failure. */
WGCP_API wgcp_ctx* wgcp_create(const wgcp_config* cfg, char* errbuf, int32_t errlen);

WGCP_API int32_t wgcp_start(wgcp_ctx* ctx, char* errbuf, int32_t errlen);

/*
 * The frame for one stream tick (behaviour_pacing.md). `late_ns` is how far
 * after the tick's ideal time the caller is; the pacer judges by the ideal
 * time, so a late call gets the same frame an on-time one would have.
 *
 * WGCP_OK: a new frame, read back into a ring slot the caller owns until
 * wgcp_release(). WGCP_REPEAT: nothing new, send the previous one again.
 * WGCP_CLOSED: the source is gone and nothing new came. WGCP_STOPPED.
 * One caller per stream; it should hold at most one slot at a time.
 */
WGCP_API int32_t wgcp_read_tick(wgcp_ctx* ctx, int32_t stream, int64_t late_ns, wgcp_frame* out);

/*
 * The newest frame, unpaced: waits up to timeout_ms (< 0 = forever) for a
 * frame newer than the one this call returned last, then reads it back.
 * For tools and tests. Returns WGCP_OK / WGCP_TIMEOUT / WGCP_STOPPED / WGCP_CLOSED.
 */
WGCP_API int32_t wgcp_read_latest(wgcp_ctx* ctx, int32_t stream, int32_t timeout_ms, wgcp_frame* out);

WGCP_API void wgcp_release(wgcp_ctx* ctx, int32_t stream, int32_t slot);

WGCP_API void wgcp_get_stats(wgcp_ctx* ctx, wgcp_stats* out);

/*
 * Points the running capture at another window or monitor.
 *
 * Everything downstream of the source survives: the D3D device, the shaders,
 * the output textures and the slot ring all stay as they are, so output
 * resolutions, formats and pointers do not change and a consumer (or an
 * ffmpeg pipe) never has to be restarted. Only the WGC item, the frame pool
 * and the session are rebuilt, on the library's own MTA thread.
 *
 * Frames from the previous source that have not gone out are forgotten, so
 * the cut is clean. Clears the WGCP_CLOSED state.
 *
 * Blocks until the switch has happened. Safe to call from any thread, and
 * safe to call while other threads read.
 * Returns WGCP_OK, or WGCP_ERROR with a message in errbuf (the capture is then
 * left with no source and reads report WGCP_CLOSED).
 *
 * Note: the device stays on the adapter picked for the original target, so
 * switching to a target composited by another GPU costs a cross-adapter copy
 * per frame. Recreate the context if that matters.
 */
WGCP_API int32_t wgcp_set_target(wgcp_ctx* ctx, int32_t target_kind, uint64_t target,
                                 char* errbuf, int32_t errlen);

/*
 * Replaces the sub-rectangle of the source that is captured, in the same
 * coordinates as wgcp_config::src_rect. All zeroes goes back to the whole
 * client area / monitor. Takes effect on the next frame, costs nothing, and is
 * safe to call from any thread as often as the caller likes - the web browser
 * capture re-measures the page viewport twice a second and pushes it here.
 */
WGCP_API void wgcp_set_src_rect(wgcp_ctx* ctx, int32_t x, int32_t y, int32_t w, int32_t h);

/* 1 once the source has gone away, until wgcp_set_target() picks a new one. */
WGCP_API int32_t wgcp_source_closed(wgcp_ctx* ctx);

/* Wakes every blocked read and stops the capture session. */
WGCP_API void wgcp_stop(wgcp_ctx* ctx);

WGCP_API void wgcp_destroy(wgcp_ctx* ctx);

/* Name of the adapter the capture and the shaders are running on. */
WGCP_API int32_t wgcp_adapter_name(wgcp_ctx* ctx, char* buf, int32_t len);

/*
 * Hands output 0 (it must be NV12) to the preview window as well
 * (behaviour_preview.md §1.2). `sink` comes from vsp_gpu_sink() in
 * vs_preview.dll; vs_preview.h is where struct vsp_sink is defined.
 *
 * We create two sets of shared Y/UV textures (keyed mutex, key 0 only) and
 * copy every converted frame into the set the preview did not read last,
 * without ever waiting for the lock. When the textures cannot be shared or
 * opened there is no preview of the capture (WGCP_PREVIEW_NONE, and the
 * reason goes to sink->refuse()).
 *
 * NULL forgets the sink. Once this returns, no call into the old sink is in
 * flight, so its owner may destroy it. Returns WGCP_PREVIEW_*.
 */
WGCP_API int32_t wgcp_set_preview_sink(wgcp_ctx* ctx, const struct vsp_sink* sink, char* errbuf, int32_t errlen);

#ifdef __cplusplus
}
#endif
#endif /* WGC_PIPE_H */
