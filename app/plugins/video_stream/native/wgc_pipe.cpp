/*
 * wgc_pipe.cpp - see wgc_pipe.h
 *
 * Part of the Yuina VRC tools "video_stream" plugin.
 * Licensed under the GNU General Public License v2.0 or later, because
 * get_client_box() below is adapted from OBS Studio (libobs-winrt).
 *
 * Structure, and where it came from:
 *   - WGC session setup mirrors obs-copy/libobs-winrt/winrt-capture.cpp
 *     (free-threaded frame pool, IsBorderRequired, client-area crop via DWM).
 *   - The RGB->NV12 coefficients and the "convert in a shader, never on the CPU"
 *     rule come from obs-copy/libobs/data/format_conversion.effect.
 *   - Which converted frame goes out on a stream tick is pacer.h.
 */

#define WGCP_EXPORTS
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define _SILENCE_EXPERIMENTAL_COROUTINE_DEPRECATION_WARNINGS

#include "wgc_pipe.h"
#include "pacer.h"
#include "shaders_hlsl.h"
#include "vs_preview.h" /* struct vsp_sink: the contract with the preview window */

#include <windows.h>
#include <d3d11_4.h>
#include <dxgi1_6.h>
#include <d3dcompiler.h>
#include <dwmapi.h>
#include <wrl/client.h>

#include <winrt/base.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Foundation.Metadata.h>
#include <winrt/Windows.Graphics.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>

#include <algorithm>
#include <cmath>
#include <chrono>
#include <condition_variable>
#include <cstdarg>
#include <cstdio>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

using Microsoft::WRL::ComPtr;
namespace wgc = winrt::Windows::Graphics::Capture;
namespace wgdx = winrt::Windows::Graphics::DirectX;

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

static void set_err(char *buf, int32_t len, const char *fmt, ...)
{
    if (!buf || len <= 0)
        return;
    va_list ap;
    va_start(ap, fmt);
    _vsnprintf_s(buf, (size_t)len, _TRUNCATE, fmt, ap);
    va_end(ap);
}

/*
 * Hold the process MTA open for good.
 *
 * The control thread does CoInitializeEx(MULTITHREADED) / CoUninitialize, and
 * when it is the only MTA thread that CoUninitialize destroys the apartment.
 * WGC built its capture objects there and handed them our D3D11 device, so
 * releasing the device's last reference afterwards faults inside Release().
 * That is reachable in the ordinary way: capture a window, close the window,
 * shut the capture down. CoIncrementMTAUsage keeps the apartment alive without
 * a thread of its own; there is deliberately no matching decrement, because a
 * decrement would bring the same teardown back.
 */
static void keep_mta_alive(void)
{
    static std::once_flag once;
    std::call_once(once, []() {
        CO_MTA_USAGE_COOKIE cookie = nullptr;
        CoIncrementMTAUsage(&cookie);
    });
}

static int64_t now_qpc(void)
{
    LARGE_INTEGER li;
    QueryPerformanceCounter(&li);
    return li.QuadPart;
}

static int64_t qpc_freq(void)
{
    LARGE_INTEGER f;
    QueryPerformanceFrequency(&f);
    return f.QuadPart;
}

/* WGC's SystemRelativeTime counts 100 ns units on the QPC timeline. */
static int64_t hns_to_qpc(int64_t hns, int64_t freq)
{
    const int64_t kHns = 10000000;
    if (freq == kHns)
        return hns;
    return (hns / kHns) * freq + (hns % kHns) * freq / kHns;
}

/*
 * How often the control thread checks that the target window still exists.
 * This is the notification latency for a closed window, and it is cheap:
 * one IsWindow() call per tick, on a thread that is otherwise asleep.
 */
static const DWORD kWatchdogMs = 100;

/* round down to a multiple of 2; NV12 has no odd dimensions */
static inline int even_floor(int v) { return v & ~1; }

/* ------------------------------------------------------------------ */
/* internal types                                                      */
/* ------------------------------------------------------------------ */

/* Most taps per axis the area filter takes; 32 source texels per output pixel. */
static const int kMaxTaps = 16;

/* A read gives up on the GPU after this long (a lost device, in practice). */
static const int kReadTimeoutMs = 100;

struct Slot {
    uint8_t *data = nullptr;
    int32_t size = 0;
    int32_t state = 0; /* 0 free, 2 held by the caller, 3 being written */
};

/* One converted frame: the render targets of one output. */
struct TexSet {
    ComPtr<ID3D11Texture2D> y, uv, bgra;
    ComPtr<ID3D11RenderTargetView> rtv_y, rtv_uv, rtv_bgra;
};

struct Stream {
    wgcp_stream_desc desc{};

    /* every frame is converted into one of these; the pacer says which one
     * to write and which one goes out on a tick (pacer.h) */
    TexSet sets[wgcp::Pacer::kSets];
    wgcp::Pacer pacer; /* under gpu_mtx */

    /* one read at a time: copy the chosen set here, then map it */
    ComPtr<ID3D11Texture2D> stg_a, stg_b;
    std::mutex rd_mtx;
    int64_t latest_read = -1; /* wgcp_read_latest: the index it returned last */

    /* where the caller picks frames up */
    std::vector<Slot> slots;
    std::mutex mtx;
    std::condition_variable cv; /* a frame was converted (wgcp_read_latest) */
    int64_t converted = -1;     /* newest converted index, under mtx */

    /* resolved once the source size is known */
    D3D11_VIEWPORT vp_main{}, vp_chroma{};
    bool need_clear = false;
    float luma_foot[4] = {0, 0, 1, 1};   /* footprint in source uv + taps per axis */
    float chroma_foot[4] = {0, 0, 1, 1};

    int32_t frame_bytes = 0, stride = 0;
    int64_t read_max = 0; /* QPC */
};

struct wgcp_ctx {
    wgcp_config cfg{};
    int64_t freq = 1;

    /* D3D */
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> ctx;
    ComPtr<ID3D11VertexShader> vs;
    ComPtr<ID3D11PixelShader> ps_copy, ps_luma, ps_chroma;
    ComPtr<ID3D11SamplerState> sampler;
    ComPtr<ID3D11RasterizerState> raster;
    ComPtr<ID3D11Buffer> cbuf;
    std::string adapter_name;

    /* WinRT capture */
    wgdx::Direct3D11::IDirect3DDevice winrt_device{nullptr};
    wgc::GraphicsCaptureItem item{nullptr};
    wgc::Direct3D11CaptureFramePool pool{nullptr};
    wgc::GraphicsCaptureSession session{nullptr};
    wgc::Direct3D11CaptureFramePool::FrameArrived_revoker frame_arrived;
    wgc::GraphicsCaptureItem::Closed_revoker item_closed;
    winrt::Windows::Graphics::SizeInt32 last_size{0, 0};

    /* the source as the shaders read it; the size drives every stream's geometry */
    ComPtr<ID3D11Texture2D> src_copy; /* only when the capture texture cannot be bound as an SRV */
    ComPtr<ID3D11ShaderResourceView> src_copy_srv;
    /* the frame pool cycles through a handful of textures; keep their SRVs */
    std::vector<std::pair<ComPtr<ID3D11Texture2D>, ComPtr<ID3D11ShaderResourceView>>> srv_cache;
    UINT src_w = 0, src_h = 0;

    /* sub-rectangle of the source, replaced while running (wgcp_set_src_rect) */
    std::mutex rect_mtx;
    int32_t rect[4] = {0, 0, 0, 0};

    int arrived_refresh_check = 0; /* frames until DWM's refresh is asked again */

    /* the rate ceiling: MinUpdateInterval when the session has it, else ours */
    volatile LONG min_update = 0;
    int64_t cap_period_qpc = 0;
    int64_t cap_next_qpc = 0;

    std::vector<Stream *> streams;

    /* the preview window (wgcp_set_preview_sink); all of it under gpu_mtx */
    const vsp_sink *sink = nullptr;
    int32_t preview_mode = WGCP_PREVIEW_NONE;
    ComPtr<ID3D11Texture2D> share_y[2], share_uv[2];
    ComPtr<IDXGIKeyedMutex> share_ky[2], share_kuv[2];
    int share_last_written = 1;
    int64_t preview_shared = 0, preview_busy = 0;
    int64_t adapter_luid = 0;

    std::mutex gpu_mtx; /* the immediate context, the pacers, the preview */
    std::thread control;
    HANDLE ready_evt = nullptr;
    HANDLE stop_evt = nullptr;
    volatile LONG started = 0;
    volatile LONG stopped = 0;
    std::string start_error;

    /* retargeting: the caller parks a request here and the control thread,
     * which is the only thread allowed to touch WinRT objects, performs it */
    HANDLE retarget_evt = nullptr;
    HANDLE retarget_done_evt = nullptr;
    std::mutex ctl_mtx;     /* one wgcp_set_target() at a time              */
    std::mutex pending_mtx; /* guards the fields below                      */
    int32_t pending_kind = 0;
    uint64_t pending_target = 0;
    std::string retarget_error;
    volatile LONG source_closed = 0;

    /* counters */
    volatile LONG64 frames_arrived = 0;
    volatile LONG64 frames_rendered = 0;
    volatile LONG64 frames_capped = 0;
    volatile LONG64 readback_waits = 0;
    volatile LONG64 readback_failed = 0;

    void on_frame_arrived(wgc::Direct3D11CaptureFramePool const &sender,
                          winrt::Windows::Foundation::IInspectable const &);
    void on_item_closed(wgc::GraphicsCaptureItem const &sender,
                        winrt::Windows::Foundation::IInspectable const &);
    void set_source_size(UINT w, UINT h);
    void resolve_stream_geometry(Stream *s);
    void share_frame(const TexSet &t, int64_t fidx, int64_t ts);

    /* source lifetime, all of it on the control thread except mark_closed */
    bool open_session(int32_t kind, uint64_t target, std::string &err);
    void close_session();
    void reset_source_state();
    void mark_source_closed();
};

/* ------------------------------------------------------------------ */
/* colour matrices (BT.709), matching libobs/data/format_conversion.effect */
/* ------------------------------------------------------------------ */

struct ColorCB {
    float luma_foot[4];
    float chroma_foot[4];
    float y[4];
    float u[4];
    float v[4];
    float src_map[4];   /* crop rectangle in texture uv: offset, size (shaders_hlsl.h) */
    float src_clamp[4]; /* first and last texel centre of the rectangle, in texture uv */
};

static void fill_color_matrix(ColorCB &cb, int range)
{
    if (range == WGCP_RANGE_FULL) {
        cb.y[0] = 0.2126f;    cb.y[1] = 0.7152f;    cb.y[2] = 0.0722f;    cb.y[3] = 0.0f;
        cb.u[0] = -0.114572f; cb.u[1] = -0.385428f; cb.u[2] = 0.5f;       cb.u[3] = 0.501961f;
        cb.v[0] = 0.5f;       cb.v[1] = -0.454153f; cb.v[2] = -0.045847f; cb.v[3] = 0.501961f;
    } else {
        /* studio swing: Y in 16..235, CbCr in 16..240 */
        cb.y[0] = 0.182586f;  cb.y[1] = 0.614231f;  cb.y[2] = 0.062007f;  cb.y[3] = 0.062745f;
        cb.u[0] = -0.100644f; cb.u[1] = -0.338572f; cb.u[2] = 0.439216f;  cb.u[3] = 0.501961f;
        cb.v[0] = 0.439216f;  cb.v[1] = -0.398942f; cb.v[2] = -0.040274f; cb.v[3] = 0.501961f;
    }
}

/* ------------------------------------------------------------------ */
/* device + shaders                                                    */
/* ------------------------------------------------------------------ */

static ComPtr<IDXGIAdapter1> pick_adapter(HMONITOR mon, std::string *name)
{
    ComPtr<IDXGIFactory1> factory;
    if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&factory))))
        return nullptr;

    ComPtr<IDXGIAdapter1> first;
    for (UINT i = 0;; ++i) {
        ComPtr<IDXGIAdapter1> a;
        if (factory->EnumAdapters1(i, &a) == DXGI_ERROR_NOT_FOUND)
            break;
        if (!first)
            first = a;
        for (UINT j = 0;; ++j) {
            ComPtr<IDXGIOutput> o;
            if (a->EnumOutputs(j, &o) == DXGI_ERROR_NOT_FOUND)
                break;
            DXGI_OUTPUT_DESC od{};
            if (SUCCEEDED(o->GetDesc(&od)) && od.Monitor == mon) {
                DXGI_ADAPTER_DESC1 ad{};
                if (SUCCEEDED(a->GetDesc1(&ad)) && name) {
                    char buf[256];
                    WideCharToMultiByte(CP_UTF8, 0, ad.Description, -1, buf, sizeof(buf), nullptr, nullptr);
                    *name = buf;
                }
                return a;
            }
        }
    }
    /* Monitor not owned by any enumerated output, which happens on some hybrid
     * setups. Fall back to adapter 0 rather than failing outright. */
    if (first && name) {
        DXGI_ADAPTER_DESC1 ad{};
        if (SUCCEEDED(first->GetDesc1(&ad))) {
            char buf[256];
            WideCharToMultiByte(CP_UTF8, 0, ad.Description, -1, buf, sizeof(buf), nullptr, nullptr);
            *name = std::string(buf) + " (fallback)";
        }
    }
    return first;
}

static bool compile_shader(const char *entry, const char *target, ComPtr<ID3DBlob> &blob, char *err, int32_t errlen)
{
    ComPtr<ID3DBlob> errors;
    UINT flags = D3DCOMPILE_OPTIMIZATION_LEVEL3 | D3DCOMPILE_ENABLE_STRICTNESS;
    HRESULT hr = D3DCompile(kShaderSource, sizeof(kShaderSource) - 1, "wgc_pipe.hlsl", nullptr, nullptr, entry,
                            target, flags, 0, blob.GetAddressOf(), errors.GetAddressOf());
    if (FAILED(hr)) {
        set_err(err, errlen, "D3DCompile(%s) 0x%08X: %s", entry, (unsigned)hr,
                errors ? (const char *)errors->GetBufferPointer() : "");
        return false;
    }
    return true;
}

static bool create_stream_resources(wgcp_ctx *c, Stream *s, char *err, int32_t errlen)
{
    const int W = s->desc.width, H = s->desc.height;

    auto mk_tex = [&](DXGI_FORMAT fmt, int w, int h, ComPtr<ID3D11Texture2D> &tex,
                      ComPtr<ID3D11RenderTargetView> &rtv) -> bool {
        D3D11_TEXTURE2D_DESC d{};
        d.Width = (UINT)w;
        d.Height = (UINT)h;
        d.MipLevels = 1;
        d.ArraySize = 1;
        d.Format = fmt;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_DEFAULT;
        d.BindFlags = D3D11_BIND_RENDER_TARGET;
        if (FAILED(c->device->CreateTexture2D(&d, nullptr, tex.ReleaseAndGetAddressOf()))) {
            set_err(err, errlen, "CreateTexture2D(%dx%d fmt=%d) failed", w, h, (int)fmt);
            return false;
        }
        if (FAILED(c->device->CreateRenderTargetView(tex.Get(), nullptr, rtv.ReleaseAndGetAddressOf()))) {
            set_err(err, errlen, "CreateRenderTargetView failed");
            return false;
        }
        return true;
    };

    auto mk_staging = [&](DXGI_FORMAT fmt, int w, int h, ComPtr<ID3D11Texture2D> &tex) -> bool {
        D3D11_TEXTURE2D_DESC d{};
        d.Width = (UINT)w;
        d.Height = (UINT)h;
        d.MipLevels = 1;
        d.ArraySize = 1;
        d.Format = fmt;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_STAGING;
        d.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        if (FAILED(c->device->CreateTexture2D(&d, nullptr, tex.ReleaseAndGetAddressOf()))) {
            set_err(err, errlen, "CreateTexture2D(staging %dx%d) failed", w, h);
            return false;
        }
        return true;
    };

    for (auto &t : s->sets) {
        if (s->desc.format == WGCP_FMT_NV12) {
            if (!mk_tex(DXGI_FORMAT_R8_UNORM, W, H, t.y, t.rtv_y))
                return false;
            if (!mk_tex(DXGI_FORMAT_R8G8_UNORM, W / 2, H / 2, t.uv, t.rtv_uv))
                return false;
        } else if (!mk_tex(DXGI_FORMAT_B8G8R8A8_UNORM, W, H, t.bgra, t.rtv_bgra)) {
            return false;
        }
    }
    if (s->desc.format == WGCP_FMT_NV12) {
        if (!mk_staging(DXGI_FORMAT_R8_UNORM, W, H, s->stg_a))
            return false;
        if (!mk_staging(DXGI_FORMAT_R8G8_UNORM, W / 2, H / 2, s->stg_b))
            return false;
        s->stride = W;
        s->frame_bytes = W * H * 3 / 2;
    } else {
        if (!mk_staging(DXGI_FORMAT_B8G8R8A8_UNORM, W, H, s->stg_a))
            return false;
        s->stride = W * 4;
        s->frame_bytes = W * H * 4;
    }

    s->slots.resize(s->desc.ring_slots);
    for (auto &sl : s->slots) {
        sl.data = (uint8_t *)_aligned_malloc((size_t)s->frame_bytes, 64);
        if (!sl.data) {
            set_err(err, errlen, "out of memory for ring slot (%d bytes)", s->frame_bytes);
            return false;
        }
        sl.size = s->frame_bytes;
        sl.state = 0;
    }
    s->pacer.reset(c->freq / (s->desc.fps > 0 ? s->desc.fps : 60), c->freq);
    return true;
}

/* ------------------------------------------------------------------ */
/* geometry: letterbox viewport + area-filter footprint                 */
/* ------------------------------------------------------------------ */

/* The only thing derived from the source size. Nothing to allocate: the
 * shaders read the source directly (shaders_hlsl.h). */
void wgcp_ctx::set_source_size(UINT w, UINT h)
{
    src_w = w;
    src_h = h;
    for (auto *s : streams)
        resolve_stream_geometry(s);
}

/* Taps per axis for a footprint of `ratio` source texels: at most 2 texels
 * apart, since one bilinear tap covers 2 (shaders_hlsl.h). */
static int area_taps(double ratio)
{
    const int n = (int)std::ceil(ratio / 2.0 - 1e-6);
    return std::max(1, std::min(kMaxTaps, n));
}

void wgcp_ctx::resolve_stream_geometry(Stream *s)
{
    const int W = s->desc.width, H = s->desc.height;
    int vw = W, vh = H, vx = 0, vy = 0;

    if (cfg.fit != WGCP_FIT_STRETCH && src_w && src_h) {
        const double sx = (double)W / (double)src_w;
        const double sy = (double)H / (double)src_h;
        /* pad scales to fit and leaves margins; crop scales to fill and lets the
         * viewport hang off the render target, which the rasteriser clips. */
        const double sc = (cfg.fit == WGCP_FIT_CROP) ? std::max(sx, sy) : std::min(sx, sy);
        vw = even_floor((int)((double)src_w * sc + 0.5));
        vh = even_floor((int)((double)src_h * sc + 0.5));
        if (cfg.fit == WGCP_FIT_CROP) {
            vw = std::max(even_floor(W), vw);
            vh = std::max(even_floor(H), vh);
        } else {
            vw = std::max(2, std::min(vw, even_floor(W)));
            vh = std::max(2, std::min(vh, even_floor(H)));
        }
        /* even_floor keeps both halves exact for the chroma viewport, and it
         * rounds towards -inf, so a negative offset stays even too. */
        vx = even_floor((W - vw) / 2);
        vy = even_floor((H - vh) / 2);
    }

    s->need_clear = (vw < W || vh < H);

    s->vp_main = {(FLOAT)vx, (FLOAT)vy, (FLOAT)vw, (FLOAT)vh, 0.0f, 1.0f};
    s->vp_chroma = {(FLOAT)(vx / 2), (FLOAT)(vy / 2), (FLOAT)(vw / 2), (FLOAT)(vh / 2), 0.0f, 1.0f};
    /* a crop viewport is bigger than the target; D3D11 allows that (and negative
     * offsets) as long as it stays inside the -32768..32767 viewport bounds. */

    /* One output pixel covers 1/vw of the viewport's 0..1 uv, whatever the
     * source size; a chroma pixel covers two of them. The number of taps
     * follows the ratio, per axis, so a portrait window in a 16:9 stream is
     * filtered as well as a 16:9 monitor. */
    const int cw = std::max(1, vw / 2), chh = std::max(1, vh / 2);
    const double rx = src_w ? (double)src_w / (double)vw : 1.0;
    const double ry = src_h ? (double)src_h / (double)vh : 1.0;
    s->luma_foot[0] = 1.0f / (float)vw;
    s->luma_foot[1] = 1.0f / (float)vh;
    s->luma_foot[2] = (float)area_taps(rx);
    s->luma_foot[3] = (float)area_taps(ry);
    s->chroma_foot[0] = 1.0f / (float)cw;
    s->chroma_foot[1] = 1.0f / (float)chh;
    s->chroma_foot[2] = (float)area_taps(rx * 2.0);
    s->chroma_foot[3] = (float)area_taps(ry * 2.0);
}

/* ------------------------------------------------------------------ */
/* the slots the caller holds                                          */
/* ------------------------------------------------------------------ */

/* slot states: 0 free, 2 held by the caller, 3 being written */
static int take_slot(Stream *s)
{
    std::lock_guard<std::mutex> lk(s->mtx);
    for (size_t i = 0; i < s->slots.size(); ++i) {
        if (s->slots[i].state == 0) {
            s->slots[i].state = 3;
            return (int)i;
        }
    }
    return -1; /* the caller holds every slot */
}

static void set_slot(Stream *s, int slot, int32_t state)
{
    std::lock_guard<std::mutex> lk(s->mtx);
    s->slots[slot].state = state;
}

static void copy_rows(uint8_t *dst, int dst_stride, const uint8_t *src, int src_stride, int rows)
{
    if (dst_stride == src_stride) {
        memcpy(dst, src, (size_t)dst_stride * (size_t)rows);
        return;
    }
    for (int y = 0; y < rows; ++y)
        memcpy(dst + (size_t)y * dst_stride, src + (size_t)y * src_stride, (size_t)dst_stride);
}

/* ------------------------------------------------------------------ */
/* client-area crop, adapted from libobs-winrt/winrt-capture.cpp        */
/* ------------------------------------------------------------------ */

static bool get_client_box(HWND window, UINT width, UINT height, D3D11_BOX *box)
{
    RECT client_rect{}, window_rect{};
    POINT upper_left{};

    const bool ok = !IsIconic(window) && GetClientRect(window, &client_rect) && !IsIconic(window) &&
                    client_rect.right > 0 && client_rect.bottom > 0 &&
                    DwmGetWindowAttribute(window, DWMWA_EXTENDED_FRAME_BOUNDS, &window_rect, sizeof(window_rect)) ==
                        S_OK &&
                    ClientToScreen(window, &upper_left);
    if (!ok)
        return false;

    const UINT left = (upper_left.x > window_rect.left) ? (UINT)(upper_left.x - window_rect.left) : 0u;
    const UINT top = (upper_left.y > window_rect.top) ? (UINT)(upper_left.y - window_rect.top) : 0u;

    UINT tw = 1, th = 1;
    if (width > left)
        tw = std::min<UINT>(width - left, (UINT)client_rect.right);
    if (height > top)
        th = std::min<UINT>(height - top, (UINT)client_rect.bottom);

    box->left = left;
    box->top = top;
    box->front = 0;
    box->right = left + tw;
    box->bottom = top + th;
    box->back = 1;
    return tw > 1 && th > 1;
}

/* ------------------------------------------------------------------ */
/* the preview window: shared textures (behaviour_preview.md §1.2)      */
/* ------------------------------------------------------------------ */

/*
 * Copies a converted frame of output 0 into the shared set the preview did
 * not read last. Never waits: a set held by the preview is skipped, and with
 * both held the frame is simply not shared. Called with gpu_mtx held.
 */
void wgcp_ctx::share_frame(const TexSet &t, int64_t fidx, int64_t ts)
{
    const int read = sink->last_read(sink->user);
    const int pick = (read == 0 || read == 1) ? (read ^ 1) : (share_last_written ^ 1);
    int got = -1;
    for (int attempt = 0; attempt < 2 && got < 0; ++attempt) {
        const int b = attempt == 0 ? pick : (pick ^ 1);
        if (share_ky[b]->AcquireSync(0, 0) != S_OK)
            continue;
        if (share_kuv[b]->AcquireSync(0, 0) != S_OK) {
            share_ky[b]->ReleaseSync(0);
            continue;
        }
        got = b;
    }
    if (got < 0) {
        preview_busy++;
        sink->busy(sink->user);
        return;
    }
    ctx->CopyResource(share_y[got].Get(), t.y.Get());
    ctx->CopyResource(share_uv[got].Get(), t.uv.Get());
    share_kuv[got]->ReleaseSync(0);
    share_ky[got]->ReleaseSync(0);
    share_last_written = got;
    preview_shared++;
    sink->published(sink->user, got, fidx, ts);
}

static void drop_shared(wgcp_ctx *c)
{
    for (int i = 0; i < 2; ++i) {
        c->share_y[i].Reset();
        c->share_uv[i].Reset();
        c->share_ky[i].Reset();
        c->share_kuv[i].Reset();
    }
    c->share_last_written = 1;
}

/* Creates the two shared sets and hands them over. Returns 1 when the preview
 * opened them, 0 with `reason` (VSP_REFUSE_*) otherwise. Needs gpu_mtx. */
static int make_shared(wgcp_ctx *c, Stream *s, int32_t *reason, char *err, int32_t errlen)
{
    *reason = VSP_REFUSE_NONE;
    /* the per-format "shareable" bit reads 0 for R8 / R8G8 even where sharing
     * them works; ExtendedResourceSharing and actually trying are what count
     * (measurements.md §10.1) */
    D3D11_FEATURE_DATA_D3D11_OPTIONS o{};
    if (FAILED(c->device->CheckFeatureSupport(D3D11_FEATURE_D3D11_OPTIONS, &o, sizeof(o))) ||
        !o.ExtendedResourceSharing) {
        *reason = VSP_REFUSE_NO_SHARING;
        set_err(err, errlen, "ExtendedResourceSharing is not supported");
        return 0;
    }
    const int W = s->desc.width, H = s->desc.height;
    HANDLE handles[4] = {nullptr, nullptr, nullptr, nullptr};
    bool ok = true;
    for (int i = 0; i < 4 && ok; ++i) {
        const bool is_y = (i % 2) == 0;
        D3D11_TEXTURE2D_DESC d{};
        d.Width = (UINT)(is_y ? W : W / 2);
        d.Height = (UINT)(is_y ? H : H / 2);
        d.MipLevels = 1;
        d.ArraySize = 1;
        d.Format = is_y ? DXGI_FORMAT_R8_UNORM : DXGI_FORMAT_R8G8_UNORM;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_DEFAULT;
        d.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET;
        d.MiscFlags = D3D11_RESOURCE_MISC_SHARED_NTHANDLE | D3D11_RESOURCE_MISC_SHARED_KEYEDMUTEX;
        ComPtr<ID3D11Texture2D> &tex = is_y ? c->share_y[i / 2] : c->share_uv[i / 2];
        ComPtr<IDXGIKeyedMutex> &km = is_y ? c->share_ky[i / 2] : c->share_kuv[i / 2];
        ComPtr<IDXGIResource1> res;
        HRESULT hr = c->device->CreateTexture2D(&d, nullptr, tex.ReleaseAndGetAddressOf());
        if (SUCCEEDED(hr))
            hr = tex.As(&km);
        if (SUCCEEDED(hr))
            hr = tex.As(&res);
        if (SUCCEEDED(hr))
            hr = res->CreateSharedHandle(nullptr, DXGI_SHARED_RESOURCE_READ | DXGI_SHARED_RESOURCE_WRITE, nullptr,
                                         &handles[i]);
        if (FAILED(hr)) {
            set_err(err, errlen, "shared texture %d: 0x%08X", i, (unsigned)hr);
            ok = false;
        }
    }
    int opened = 0;
    if (ok) {
        opened = c->sink->open(c->sink->user, W, H, handles, c->adapter_luid);
        if (!opened)
            set_err(err, errlen, "the preview could not open the shared textures");
    } else {
        *reason = VSP_REFUSE_NO_SHARING;
    }
    for (auto h : handles)
        if (h)
            CloseHandle(h);
    if (!opened)
        drop_shared(c);
    return opened;
}

/* ------------------------------------------------------------------ */
/* the hot path: convert every frame                                   */
/* ------------------------------------------------------------------ */

template<typename T> static winrt::com_ptr<T> dxgi_from(winrt::Windows::Foundation::IInspectable const &obj)
{
    auto access = obj.as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
    winrt::com_ptr<T> out;
    winrt::check_hresult(access->GetInterface(winrt::guid_of<T>(), out.put_void()));
    return out;
}

void wgcp_ctx::on_frame_arrived(wgc::Direct3D11CaptureFramePool const &sender,
                                winrt::Windows::Foundation::IInspectable const &)
try {
    InterlockedIncrement64(&frames_arrived);

    auto frame = sender.TryGetNextFrame();
    if (!frame)
        return;

    const auto content_size = frame.ContentSize();
    const int64_t ts = hns_to_qpc(frame.SystemRelativeTime().count(), freq);
    auto surface = dxgi_from<ID3D11Texture2D>(frame.Surface());

    D3D11_TEXTURE2D_DESC sd{};
    surface->GetDesc(&sd);

    std::lock_guard<std::mutex> lk(gpu_mtx);
    if (stopped)
        return;

    /*
     * The rate ceiling, where the session could not take MinUpdateInterval
     * (behaviour_capture.md §3). A deadline that carries over, not a minimum
     * gap: a gap under-delivers whenever the source does not arrive at a neat
     * multiple of it (measurements.md §4.3).
     */
    if (!min_update && cap_period_qpc > 0) {
        const int64_t qpc = now_qpc();
        if (cap_next_qpc != 0 && qpc < cap_next_qpc) {
            InterlockedIncrement64(&frames_capped);
            return;
        }
        cap_next_qpc = (cap_next_qpc == 0) ? qpc + cap_period_qpc : (std::max)(qpc, cap_next_qpc + cap_period_qpc);
    }

    const int64_t fidx = frames_rendered;

    /* --- decide the effective source rect ------------------------- */
    /* A window is captured whole (the DWM frame bounds, title bar included)
     * unless the caller asked for the client area, or passed a sub-rectangle:
     * that rectangle is measured from the client area's top-left. */
    int32_t r[4];
    {
        std::lock_guard<std::mutex> rl(rect_mtx);
        r[0] = rect[0]; r[1] = rect[1]; r[2] = rect[2]; r[3] = rect[3];
    }
    const bool has_rect = r[2] > 0 && r[3] > 0;
    D3D11_BOX box{};
    bool crop = false;
    UINT ew = sd.Width, eh = sd.Height;
    if (cfg.target_kind == WGCP_TARGET_WINDOW && (cfg.crop_client_area || has_rect)) {
        if (get_client_box((HWND)(uintptr_t)cfg.target, sd.Width, sd.Height, &box)) {
            crop = true;
            ew = box.right - box.left;
            eh = box.bottom - box.top;
        }
    }
    /* Then the caller's sub-rectangle, relative to whatever we just settled on,
     * clamped so a stale rectangle can never walk off the texture. */
    {
        if (has_rect) {
            const UINT ox = crop ? box.left : 0u;
            const UINT oy = crop ? box.top : 0u;
            const UINT rx = ox + (UINT)std::max(0, r[0]);
            const UINT ry = oy + (UINT)std::max(0, r[1]);
            if (rx + 2 <= ox + ew && ry + 2 <= oy + eh) {
                const UINT rw = std::min<UINT>((UINT)r[2], ox + ew - rx);
                const UINT rh = std::min<UINT>((UINT)r[3], oy + eh - ry);
                box.left = rx;
                box.top = ry;
                box.front = 0;
                box.right = rx + rw;
                box.bottom = ry + rh;
                box.back = 1;
                crop = true;
                ew = rw;
                eh = rh;
            }
        }
    }
    if (ew < 2 || eh < 2)
        return;

    /* --- get an SRV over the capture, copying only if we must ------ */
    /* The crop is not a copy: the shaders read the rectangle out of the capture
     * texture in place (src_map / src_clamp below). */
    ComPtr<ID3D11ShaderResourceView> src_srv;
    UINT tex_w = sd.Width, tex_h = sd.Height, off_x = crop ? box.left : 0u, off_y = crop ? box.top : 0u;
    if (sd.BindFlags & D3D11_BIND_SHADER_RESOURCE) {
        for (auto &e : srv_cache) {
            if (e.first.Get() == surface.get()) {
                src_srv = e.second;
                break;
            }
        }
        if (!src_srv) {
            ComPtr<ID3D11ShaderResourceView> v;
            if (SUCCEEDED(device->CreateShaderResourceView(surface.get(), nullptr, v.GetAddressOf()))) {
                if (srv_cache.size() >= 8)
                    srv_cache.clear();
                ComPtr<ID3D11Texture2D> keep = surface.get();
                srv_cache.emplace_back(keep, v);
                src_srv = v;
            }
        }
    }
    if (!src_srv) {
        D3D11_TEXTURE2D_DESC cd{};
        if (src_copy)
            src_copy->GetDesc(&cd);
        if (!src_copy || cd.Width != ew || cd.Height != eh) {
            D3D11_TEXTURE2D_DESC d{};
            d.Width = ew;
            d.Height = eh;
            d.MipLevels = 1;
            d.ArraySize = 1;
            d.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
            d.SampleDesc.Count = 1;
            d.Usage = D3D11_USAGE_DEFAULT;
            d.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
            if (FAILED(device->CreateTexture2D(&d, nullptr, src_copy.ReleaseAndGetAddressOf())))
                return;
            if (FAILED(device->CreateShaderResourceView(src_copy.Get(), nullptr,
                                                        src_copy_srv.ReleaseAndGetAddressOf())))
                return;
        }
        if (crop)
            ctx->CopySubresourceRegion(src_copy.Get(), 0, 0, 0, 0, surface.get(), 0, &box);
        else
            ctx->CopyResource(src_copy.Get(), surface.get());
        src_srv = src_copy_srv;
        tex_w = ew;
        tex_h = eh;
        off_x = off_y = 0;
    }

    if (src_w != ew || src_h != eh)
        set_source_size(ew, eh);

    const float src_map[4] = {(float)off_x / (float)tex_w, (float)off_y / (float)tex_h,
                              (float)ew / (float)tex_w, (float)eh / (float)tex_h};
    const float src_clamp[4] = {((float)off_x + 0.5f) / (float)tex_w, ((float)off_y + 0.5f) / (float)tex_h,
                                ((float)(off_x + ew) - 0.5f) / (float)tex_w,
                                ((float)(off_y + eh) - 0.5f) / (float)tex_h};

    /* --- shared state for every pass ------------------------------ */
    ID3D11ShaderResourceView *null_srv[1] = {nullptr};
    ctx->IASetInputLayout(nullptr);
    ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    ctx->VSSetShader(vs.Get(), nullptr, 0);
    ctx->RSSetState(raster.Get());
    ctx->PSSetSamplers(0, 1, sampler.GetAddressOf());
    ctx->PSSetConstantBuffers(0, 1, cbuf.GetAddressOf());
    ctx->OMSetBlendState(nullptr, nullptr, 0xffffffff);
    ctx->OMSetDepthStencilState(nullptr, 0);

    /* --- one scale + convert pass per plane, straight from the source,
     *     into the set the pacer gives up (pacer.h) -------------------- */
    const float black_y = (cfg.color_range == WGCP_RANGE_FULL) ? 0.0f : 16.0f / 255.0f;
    const float clear_y[4] = {black_y, black_y, black_y, 1.0f};
    const float clear_uv[4] = {0.501961f, 0.501961f, 0.0f, 1.0f};
    const float clear_bgra[4] = {0.0f, 0.0f, 0.0f, 1.0f};

    int written[WGCP_MAX_STREAMS];
    for (size_t si = 0; si < streams.size(); ++si) {
        Stream *s = streams[si];
        const int set = s->pacer.write_set();
        written[si] = set;
        TexSet &t = s->sets[set];

        ColorCB cb;
        fill_color_matrix(cb, cfg.color_range);
        memcpy(cb.luma_foot, s->luma_foot, sizeof(cb.luma_foot));
        memcpy(cb.chroma_foot, s->chroma_foot, sizeof(cb.chroma_foot));
        memcpy(cb.src_map, src_map, sizeof(cb.src_map));
        memcpy(cb.src_clamp, src_clamp, sizeof(cb.src_clamp));
        D3D11_MAPPED_SUBRESOURCE cm{};
        if (SUCCEEDED(ctx->Map(cbuf.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &cm))) {
            memcpy(cm.pData, &cb, sizeof(cb));
            ctx->Unmap(cbuf.Get(), 0);
        }

        if (s->desc.format == WGCP_FMT_NV12) {
            ctx->PSSetShaderResources(0, 1, null_srv);
            ctx->OMSetRenderTargets(1, t.rtv_y.GetAddressOf(), nullptr);
            if (s->need_clear)
                ctx->ClearRenderTargetView(t.rtv_y.Get(), clear_y);
            ctx->PSSetShaderResources(0, 1, src_srv.GetAddressOf());
            ctx->RSSetViewports(1, &s->vp_main);
            ctx->PSSetShader(ps_luma.Get(), nullptr, 0);
            ctx->Draw(3, 0);

            ctx->PSSetShaderResources(0, 1, null_srv);
            ctx->OMSetRenderTargets(1, t.rtv_uv.GetAddressOf(), nullptr);
            if (s->need_clear)
                ctx->ClearRenderTargetView(t.rtv_uv.Get(), clear_uv);
            ctx->PSSetShaderResources(0, 1, src_srv.GetAddressOf());
            ctx->RSSetViewports(1, &s->vp_chroma);
            ctx->PSSetShader(ps_chroma.Get(), nullptr, 0);
            ctx->Draw(3, 0);

            /* the preview gets every converted frame, straight from VRAM */
            if (si == 0 && sink && preview_mode == WGCP_PREVIEW_GPU) {
                ctx->PSSetShaderResources(0, 1, null_srv);
                ctx->OMSetRenderTargets(0, nullptr, nullptr);
                share_frame(t, fidx, ts);
            }
        } else {
            ctx->PSSetShaderResources(0, 1, null_srv);
            ctx->OMSetRenderTargets(1, t.rtv_bgra.GetAddressOf(), nullptr);
            if (s->need_clear)
                ctx->ClearRenderTargetView(t.rtv_bgra.Get(), clear_bgra);
            ctx->PSSetShaderResources(0, 1, src_srv.GetAddressOf());
            ctx->RSSetViewports(1, &s->vp_main);
            ctx->PSSetShader(ps_copy.Get(), nullptr, 0);
            ctx->Draw(3, 0);
        }
    }

    ctx->PSSetShaderResources(0, 1, null_srv);
    ctx->OMSetRenderTargets(0, nullptr, nullptr);
    ctx->Flush();

    /* the display refresh, for the pacer (pacer.h). Asked every half second or so:
     * it only changes when the display mode does. */
    if (arrived_refresh_check <= 0) {
        DWM_TIMING_INFO ti{};
        ti.cbSize = sizeof(ti);
        const int64_t period = SUCCEEDED(DwmGetCompositionTimingInfo(nullptr, &ti)) ? (int64_t)ti.qpcRefreshPeriod : 0;
        for (auto *s : streams)
            s->pacer.set_refresh(period);
        arrived_refresh_check = 30;
    }
    --arrived_refresh_check;

    /* the frame is queued on the GPU: from now on a read can pick it */
    const int64_t arrived = now_qpc();
    for (size_t si = 0; si < streams.size(); ++si) {
        Stream *s = streams[si];
        s->pacer.on_frame(written[si], ts, arrived, fidx);
        {
            std::lock_guard<std::mutex> sl(s->mtx);
            s->converted = fidx;
        }
        s->cv.notify_all();
    }

    InterlockedIncrement64(&frames_rendered);

    if (content_size.Width != last_size.Width || content_size.Height != last_size.Height) {
        pool.Recreate(winrt_device, wgdx::DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, content_size);
        last_size = content_size;
        srv_cache.clear();
    }

    frame.Close();
} catch (...) {
    /* a lost device or a closed capture item lands here; keep the thread alive */
}

/* ------------------------------------------------------------------ */
/* reading one converted frame back                                    */
/* ------------------------------------------------------------------ */

/*
 * The copy of `set` into the staging texture has been issued (with gpu_mtx
 * held, so the capture thread could not overwrite the set first). Waits for
 * the GPU without holding gpu_mtx, copies the pixels into `slot` and hands it
 * over. Called with the stream's rd_mtx held.
 */
static int32_t finish_read(wgcp_ctx *c, Stream *s, int slot, const wgcp::Pacer::Frame &meta, int64_t t0,
                           wgcp_frame *out)
{
    const int64_t limit = t0 + c->freq * kReadTimeoutMs / 1000;
    const int64_t spin = t0 + c->freq / 2000; /* yield for the first 0.5 ms, then sleep */
    bool waited = false;
    D3D11_MAPPED_SUBRESOURCE m{};
    for (;;) {
        HRESULT hr;
        {
            std::lock_guard<std::mutex> lk(c->gpu_mtx);
            if (c->stopped) {
                set_slot(s, slot, 0);
                return WGCP_STOPPED;
            }
            hr = c->ctx->Map(s->stg_a.Get(), 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT, &m);
        }
        if (SUCCEEDED(hr))
            break;
        const int64_t now = now_qpc();
        if (hr != DXGI_ERROR_WAS_STILL_DRAWING || now > limit) {
            InterlockedIncrement64(&c->readback_failed);
            set_slot(s, slot, 0);
            return WGCP_REPEAT;
        }
        waited = true;
        if (now < spin)
            SwitchToThread();
        else
            Sleep(1);
    }
    if (waited)
        InterlockedIncrement64(&c->readback_waits);

    /* A mapped staging texture may be read without the context lock; only
     * Map / Unmap go through the context. */
    uint8_t *dst = s->slots[slot].data;
    const int H = s->desc.height;
    copy_rows(dst, s->stride, (const uint8_t *)m.pData, (int)m.RowPitch, H);
    D3D11_MAPPED_SUBRESOURCE m2{};
    bool ok = true;
    {
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        c->ctx->Unmap(s->stg_a.Get(), 0);
        /* the UV copy went in right after the Y copy: done by now */
        if (s->desc.format == WGCP_FMT_NV12)
            ok = SUCCEEDED(c->ctx->Map(s->stg_b.Get(), 0, D3D11_MAP_READ, 0, &m2));
    }
    if (s->desc.format == WGCP_FMT_NV12) {
        if (!ok) {
            InterlockedIncrement64(&c->readback_failed);
            set_slot(s, slot, 0);
            return WGCP_REPEAT;
        }
        copy_rows(dst + (size_t)s->stride * H, s->stride, (const uint8_t *)m2.pData, (int)m2.RowPitch, H / 2);
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        c->ctx->Unmap(s->stg_b.Get(), 0);
    }

    s->read_max = std::max(s->read_max, now_qpc() - t0);
    set_slot(s, slot, 2);
    out->data = dst;
    out->size = s->frame_bytes;
    out->width = s->desc.width;
    out->height = s->desc.height;
    out->stride = s->stride;
    out->format = s->desc.format;
    out->slot = slot;
    out->frame_index = meta.index;
    out->ts = meta.raw;
    out->arrived = meta.arrived;
    return WGCP_OK;
}

/* Issues the copy of `set` into the staging texture. Needs gpu_mtx. */
static void issue_copy(wgcp_ctx *c, Stream *s, int set)
{
    const TexSet &t = s->sets[set];
    if (s->desc.format == WGCP_FMT_NV12) {
        c->ctx->CopyResource(s->stg_a.Get(), t.y.Get());
        c->ctx->CopyResource(s->stg_b.Get(), t.uv.Get());
    } else {
        c->ctx->CopyResource(s->stg_a.Get(), t.bgra.Get());
    }
    c->ctx->Flush();
}

/* ------------------------------------------------------------------ */
/* source lifetime: open / close / retarget                            */
/* ------------------------------------------------------------------ */

/*
 * WGC raises this when the item stops existing - the window was closed, the
 * monitor was unplugged. It arrives on a thread pool thread, so all we do is
 * latch the fact and wake everyone parked in a read; tearing the session down
 * here would mean destroying WinRT objects from inside their own event handler.
 */
void wgcp_ctx::on_item_closed(wgc::GraphicsCaptureItem const &, winrt::Windows::Foundation::IInspectable const &)
{
    mark_source_closed();
}

void wgcp_ctx::mark_source_closed()
{
    if (InterlockedCompareExchange(&source_closed, 1, 0) != 0)
        return; /* already latched */
    for (auto *s : streams) {
        std::lock_guard<std::mutex> lk(s->mtx); /* so no waiter misses the flag */
        s->cv.notify_all();
    }
}

/* Control thread only. winrt_device must already exist. */
bool wgcp_ctx::open_session(int32_t kind, uint64_t target, std::string &err)
{
    try {
        auto factory = winrt::get_activation_factory<wgc::GraphicsCaptureItem>();
        auto interop = factory.as<::IGraphicsCaptureItemInterop>();

        wgc::GraphicsCaptureItem it{nullptr};
        HRESULT hr;
        if (kind == WGCP_TARGET_WINDOW)
            hr = interop->CreateForWindow((HWND)(uintptr_t)target,
                                          winrt::guid_of<wgc::GraphicsCaptureItem>(), winrt::put_abi(it));
        else
            hr = interop->CreateForMonitor((HMONITOR)(uintptr_t)target,
                                           winrt::guid_of<wgc::GraphicsCaptureItem>(), winrt::put_abi(it));
        if (FAILED(hr) || !it) {
            char buf[128];
            _snprintf_s(buf, _TRUNCATE, "CreateFor%s failed 0x%08X",
                        kind == WGCP_TARGET_WINDOW ? "Window" : "Monitor", (unsigned)hr);
            err = buf;
            return false;
        }

        item = it;
        last_size = item.Size();
        pool = wgc::Direct3D11CaptureFramePool::CreateFreeThreaded(
            winrt_device, wgdx::DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, last_size);
        session = pool.CreateCaptureSession(item);

        using winrt::Windows::Foundation::Metadata::ApiInformation;
        if (!cfg.draw_border &&
            ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",
                                              L"IsBorderRequired")) {
            try {
                wgc::GraphicsCaptureAccess::RequestAccessAsync(wgc::GraphicsCaptureAccessKind::Borderless).get();
                session.IsBorderRequired(false);
            } catch (...) {
            }
        }
        if (ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",
                                              L"IsCursorCaptureEnabled"))
            session.IsCursorCaptureEnabled(cfg.capture_cursor != 0);

        /*
         * The rate ceiling (behaviour_capture.md §3). MinUpdateInterval keeps
         * frames closer together than the interval from being delivered at
         * all, so it is set well above the rates we want (1.5x): asked for at
         * exactly 16.67 ms on a 60Hz display it delivers 46 fps instead of 58
         * (measurements.md §4.3), because a frame landing a hair early waits a
         * whole refresh. Without the property on_frame_arrived applies the
         * same ceiling itself.
         */
        LONG use_min = 0;
        if (cfg.min_update_interval_ns > 0 &&
            ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",
                                              L"MinUpdateInterval")) {
            try {
                session.MinUpdateInterval(winrt::Windows::Foundation::TimeSpan{cfg.min_update_interval_ns / 100});
                use_min = 1;
            } catch (...) {
            }
        }
        InterlockedExchange(&min_update, use_min);

        item_closed = item.Closed(winrt::auto_revoke, {this, &wgcp_ctx::on_item_closed});
        frame_arrived = pool.FrameArrived(winrt::auto_revoke, {this, &wgcp_ctx::on_frame_arrived});
        session.StartCapture();
        return true;
    } catch (winrt::hresult_error const &e) {
        char buf[512];
        _snprintf_s(buf, _TRUNCATE, "WGC start failed 0x%08X: %ls", (unsigned)e.code().value, e.message().c_str());
        err = buf;
    } catch (std::exception const &e) {
        err = e.what();
    } catch (...) {
        err = "WGC start failed";
    }
    close_session();
    return false;
}

/* Control thread only. After this returns no more frames can arrive. */
void wgcp_ctx::close_session()
{
    try {
        frame_arrived.revoke();
    } catch (...) {
    }
    try {
        item_closed.revoke();
    } catch (...) {
    }
    try {
        if (session)
            session.Close();
    } catch (...) {
    }
    try {
        if (pool)
            pool.Close();
    } catch (...) {
    }
    session = nullptr;
    pool = nullptr;
    item = nullptr;
}

/*
 * Forget everything that was derived from the old source, keeping everything
 * the caller can see. src_w = 0 makes the next frame recompute the filter
 * footprint and the letterbox, whatever size the new source turns out to be.
 * Converted frames that have not gone out are forgotten so the switch does not
 * leak a frame of the previous window; slots the caller holds are left alone,
 * because their pointers are still in its hands.
 */
void wgcp_ctx::reset_source_state()
{
    std::lock_guard<std::mutex> lk(gpu_mtx);
    src_w = src_h = 0;
    cap_next_qpc = 0;
    srv_cache.clear();
    src_copy.Reset();
    src_copy_srv.Reset();
    last_size = {0, 0};
    for (auto *s : streams)
        s->pacer.clear();
}

/* ------------------------------------------------------------------ */
/* public API                                                          */
/* ------------------------------------------------------------------ */

extern "C" {

WGCP_API int32_t wgcp_set_dpi_aware(void)
{
    return SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) ? WGCP_OK : WGCP_ERROR;
}

WGCP_API int32_t wgcp_is_supported(void)
{
    try {
        return winrt::Windows::Foundation::Metadata::ApiInformation::IsApiContractPresent(
                   L"Windows.Foundation.UniversalApiContract", 8)
                   ? 1
                   : 0;
    } catch (...) {
        return 0;
    }
}

WGCP_API wgcp_ctx *wgcp_create(const wgcp_config *cfg_in, char *err, int32_t errlen)
{
    if (!cfg_in) {
        set_err(err, errlen, "null config");
        return nullptr;
    }

    wgcp_config cfg = *cfg_in;
    if (cfg.num_streams < 1 || cfg.num_streams > WGCP_MAX_STREAMS) {
        set_err(err, errlen, "num_streams must be 1..%d", WGCP_MAX_STREAMS);
        return nullptr;
    }
    if (cfg.fit != WGCP_FIT_PAD && cfg.fit != WGCP_FIT_CROP && cfg.fit != WGCP_FIT_STRETCH)
        cfg.fit = WGCP_FIT_PAD;
    if (cfg.min_update_interval_ns < 0)
        cfg.min_update_interval_ns = 0;

    for (int i = 0; i < cfg.num_streams; ++i) {
        wgcp_stream_desc &d = cfg.streams[i];
        d.width = even_floor(d.width);
        d.height = even_floor(d.height);
        if (d.width < 16 || d.height < 16) {
            set_err(err, errlen, "stream %d: size %dx%d is too small", i, d.width, d.height);
            return nullptr;
        }
        if (d.format != WGCP_FMT_NV12 && d.format != WGCP_FMT_BGRA) {
            set_err(err, errlen, "stream %d: unknown format %d", i, d.format);
            return nullptr;
        }
        if (d.ring_slots < 2 || d.ring_slots > WGCP_MAX_SLOTS)
            d.ring_slots = 3;
        if (d.fps <= 0 || d.fps > 1000)
            d.fps = 60;
    }

    HMONITOR mon = nullptr;
    if (cfg.target_kind == WGCP_TARGET_WINDOW) {
        HWND hwnd = (HWND)(uintptr_t)cfg.target;
        if (!IsWindow(hwnd)) {
            set_err(err, errlen, "target is not a window");
            return nullptr;
        }
        mon = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
    } else {
        mon = (HMONITOR)(uintptr_t)cfg.target;
    }

    keep_mta_alive();

    wgcp_ctx *c = new wgcp_ctx();
    c->cfg = cfg;
    c->freq = qpc_freq();
    for (int i = 0; i < 4; ++i)
        c->rect[i] = cfg.src_rect[i];
    if (cfg.min_update_interval_ns > 0)
        c->cap_period_qpc = (int64_t)((double)cfg.min_update_interval_ns * (double)c->freq / 1e9);

    /* Capture and shaders must live on the GPU that composites the target,
     * otherwise every frame takes a cross-adapter trip. */
    ComPtr<IDXGIAdapter1> adapter = pick_adapter(mon, &c->adapter_name);

    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    D3D_FEATURE_LEVEL levels[] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0};
    D3D_FEATURE_LEVEL got{};
    HRESULT hr = D3D11CreateDevice(adapter.Get(), adapter ? D3D_DRIVER_TYPE_UNKNOWN : D3D_DRIVER_TYPE_HARDWARE,
                                   nullptr, flags, levels, ARRAYSIZE(levels), D3D11_SDK_VERSION,
                                   c->device.GetAddressOf(), &got, c->ctx.GetAddressOf());
    if (FAILED(hr)) {
        set_err(err, errlen, "D3D11CreateDevice 0x%08X", (unsigned)hr);
        delete c;
        return nullptr;
    }

    {
        ComPtr<IDXGIDevice> dd;
        ComPtr<IDXGIAdapter> ad;
        DXGI_ADAPTER_DESC desc{};
        if (SUCCEEDED(c->device.As(&dd)) && SUCCEEDED(dd->GetAdapter(&ad)) && SUCCEEDED(ad->GetDesc(&desc)))
            c->adapter_luid = (int64_t)(((uint64_t)(uint32_t)desc.AdapterLuid.HighPart << 32) |
                                        (uint64_t)desc.AdapterLuid.LowPart);
    }

    /* WGC delivers frames on thread-pool threads, the reads come from the caller */
    ComPtr<ID3D11Multithread> mt;
    if (SUCCEEDED(c->ctx.As(&mt)))
        mt->SetMultithreadProtected(TRUE);

    ComPtr<ID3DBlob> blob;
    if (!compile_shader("VSFullscreen", "vs_5_0", blob, err, errlen)) { delete c; return nullptr; }
    c->device->CreateVertexShader(blob->GetBufferPointer(), blob->GetBufferSize(), nullptr, c->vs.GetAddressOf());

    struct { const char *entry; ComPtr<ID3D11PixelShader> *out; } pss[] = {
        {"PSCopy", &c->ps_copy},
        {"PSLuma", &c->ps_luma},   {"PSChroma", &c->ps_chroma},
    };
    for (auto &p : pss) {
        ComPtr<ID3DBlob> b;
        if (!compile_shader(p.entry, "ps_5_0", b, err, errlen)) { delete c; return nullptr; }
        c->device->CreatePixelShader(b->GetBufferPointer(), b->GetBufferSize(), nullptr, p.out->GetAddressOf());
    }

    D3D11_SAMPLER_DESC sam{};
    sam.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
    sam.AddressU = sam.AddressV = sam.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
    sam.MaxLOD = D3D11_FLOAT32_MAX;
    c->device->CreateSamplerState(&sam, c->sampler.GetAddressOf());

    /* the fullscreen triangle is wound the "wrong" way for the default state */
    D3D11_RASTERIZER_DESC rs{};
    rs.FillMode = D3D11_FILL_SOLID;
    rs.CullMode = D3D11_CULL_NONE;
    rs.DepthClipEnable = TRUE;
    c->device->CreateRasterizerState(&rs, c->raster.GetAddressOf());

    D3D11_BUFFER_DESC bd{};
    bd.ByteWidth = sizeof(ColorCB);
    bd.Usage = D3D11_USAGE_DYNAMIC;
    bd.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    bd.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    if (FAILED(c->device->CreateBuffer(&bd, nullptr, c->cbuf.GetAddressOf()))) {
        set_err(err, errlen, "CreateBuffer(constant) failed");
        delete c;
        return nullptr;
    }

    for (int i = 0; i < cfg.num_streams; ++i) {
        Stream *s = new Stream();
        s->desc = cfg.streams[i];
        if (!create_stream_resources(c, s, err, errlen)) {
            for (auto &sl : s->slots)
                if (sl.data)
                    _aligned_free(sl.data);
            delete s;
            delete c;
            return nullptr;
        }
        c->streams.push_back(s);
    }

    c->ready_evt = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    c->stop_evt = CreateEventW(nullptr, TRUE, FALSE, nullptr); /* manual: stays set */
    c->retarget_evt = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    c->retarget_done_evt = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    return c;
}

WGCP_API int32_t wgcp_start(wgcp_ctx *c, char *err, int32_t errlen)
{
    if (!c)
        return WGCP_ERROR;
    if (InterlockedCompareExchange(&c->started, 1, 0) != 0)
        return WGCP_OK;

    /* Everything WinRT happens on a thread we own and keep in the MTA, so the
     * caller's apartment (Python may already be in an STA) cannot deadlock us. */
    c->control = std::thread([c]() {
        HRESULT co = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        try {
            ComPtr<IDXGIDevice> dxgi;
            c->device.As(&dxgi);
            winrt::com_ptr<::IInspectable> insp;
            winrt::check_hresult(CreateDirect3D11DeviceFromDXGIDevice(dxgi.Get(), insp.put()));
            c->winrt_device = insp.as<wgdx::Direct3D11::IDirect3DDevice>();

            std::string err;
            if (!c->open_session(c->cfg.target_kind, c->cfg.target, err))
                c->start_error = err;
        } catch (winrt::hresult_error const &e) {
            char buf[512];
            _snprintf_s(buf, _TRUNCATE, "WGC start failed 0x%08X: %ls", (unsigned)e.code().value,
                        e.message().c_str());
            c->start_error = buf;
        } catch (std::exception const &e) {
            c->start_error = e.what();
        } catch (...) {
            c->start_error = "WGC start failed";
        }

        SetEvent(c->ready_evt);

        /*
         * From here on this thread does three things and nothing else: it waits
         * to be stopped, it performs retarget requests (WinRT objects may only
         * be built and torn down here), and it watches the target window.
         *
         * The watchdog is not a safety net, it is the mechanism: measured on
         * Win11 26200, closing a captured window does NOT raise
         * GraphicsCaptureItem::Closed, so polling IsWindow() is what actually
         * detects it. The Closed handler stays because it is what reports a
         * monitor being unplugged, where there is no HWND to poll.
         */
        HANDLE waits[2] = {c->stop_evt, c->retarget_evt};
        for (;;) {
            const DWORD w = WaitForMultipleObjects(2, waits, FALSE, kWatchdogMs);
            if (w == WAIT_OBJECT_0)
                break; /* stopped */

            if (w == WAIT_TIMEOUT) {
                if (!c->source_closed && c->cfg.target_kind == WGCP_TARGET_WINDOW &&
                    !IsWindow((HWND)(uintptr_t)c->cfg.target))
                    c->mark_source_closed();
                continue;
            }
            if (w != WAIT_OBJECT_0 + 1)
                break; /* a handle went bad; do not spin */

            /* ---- retarget ---------------------------------------- */
            int32_t kind;
            uint64_t target;
            {
                std::lock_guard<std::mutex> lk(c->pending_mtx);
                kind = c->pending_kind;
                target = c->pending_target;
            }

            c->close_session(); /* no frame can arrive after this returns */
            c->reset_source_state();
            {
                /* on_frame_arrived reads cfg.target for the client-area crop */
                std::lock_guard<std::mutex> lk(c->gpu_mtx);
                c->cfg.target_kind = kind;
                c->cfg.target = target;
            }
            /* cleared before StartCapture so a Closed on the new item wins */
            InterlockedExchange(&c->source_closed, 0);

            std::string err;
            const bool ok = c->open_session(kind, target, err);
            {
                std::lock_guard<std::mutex> lk(c->pending_mtx);
                c->retarget_error = ok ? std::string() : err;
            }
            if (!ok)
                c->mark_source_closed(); /* nothing will come; wake the readers */
            SetEvent(c->retarget_done_evt);
        }

        c->close_session();
        c->winrt_device = nullptr;
        if (SUCCEEDED(co))
            CoUninitialize();
    });

    WaitForSingleObject(c->ready_evt, INFINITE);
    if (!c->start_error.empty()) {
        set_err(err, errlen, "%s", c->start_error.c_str());
        return WGCP_ERROR;
    }
    return WGCP_OK;
}

WGCP_API int32_t wgcp_read_tick(wgcp_ctx *c, int32_t idx, int64_t late_ns, wgcp_frame *out)
{
    if (!c || !out || idx < 0 || idx >= (int32_t)c->streams.size())
        return WGCP_ERROR;
    Stream *s = c->streams[idx];
    std::lock_guard<std::mutex> rd(s->rd_mtx);
    if (c->stopped)
        return WGCP_STOPPED;

    const int64_t t0 = now_qpc();
    const int64_t late = late_ns > 0 ? (int64_t)((double)late_ns * (double)c->freq / 1e9) : 0;
    const int slot = take_slot(s);
    if (slot < 0) {
        InterlockedIncrement64(&c->readback_failed);
        return WGCP_REPEAT; /* the caller holds every slot; leave the frame for the next tick */
    }
    wgcp::Pacer::Frame meta;
    {
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        if (c->stopped) {
            set_slot(s, slot, 0);
            return WGCP_STOPPED;
        }
        const int set = s->pacer.pick(t0 - late, t0);
        if (set < 0) {
            set_slot(s, slot, 0);
            return c->source_closed ? WGCP_CLOSED : WGCP_REPEAT;
        }
        meta = s->pacer.set(set);
        issue_copy(c, s, set);
    }
    return finish_read(c, s, slot, meta, t0, out);
}

WGCP_API int32_t wgcp_read_latest(wgcp_ctx *c, int32_t idx, int32_t timeout_ms, wgcp_frame *out)
{
    if (!c || !out || idx < 0 || idx >= (int32_t)c->streams.size())
        return WGCP_ERROR;
    Stream *s = c->streams[idx];
    std::lock_guard<std::mutex> rd(s->rd_mtx);
    {
        std::unique_lock<std::mutex> lk(s->mtx);
        auto ready = [&]() { return c->stopped || c->source_closed || s->converted > s->latest_read; };
        if (timeout_ms < 0)
            s->cv.wait(lk, ready);
        else
            s->cv.wait_for(lk, std::chrono::milliseconds(timeout_ms), ready);
        if (c->stopped)
            return WGCP_STOPPED;
        if (s->converted <= s->latest_read)
            return c->source_closed ? WGCP_CLOSED : WGCP_TIMEOUT;
    }
    const int64_t t0 = now_qpc();
    const int slot = take_slot(s);
    if (slot < 0)
        return WGCP_TIMEOUT;
    wgcp::Pacer::Frame meta;
    {
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        int best = -1;
        for (int i = 0; i < wgcp::Pacer::kSets; ++i)
            if (s->pacer.set(i).index >= 0 && (best < 0 || s->pacer.set(i).index > s->pacer.set(best).index))
                best = i;
        if (best < 0) {
            set_slot(s, slot, 0);
            return WGCP_TIMEOUT;
        }
        meta = s->pacer.set(best);
        issue_copy(c, s, best);
    }
    const int32_t rc = finish_read(c, s, slot, meta, t0, out);
    if (rc == WGCP_OK)
        s->latest_read = meta.index;
    return rc;
}

WGCP_API void wgcp_release(wgcp_ctx *c, int32_t idx, int32_t slot)
{
    if (!c || idx < 0 || idx >= (int32_t)c->streams.size())
        return;
    Stream *s = c->streams[idx];
    std::lock_guard<std::mutex> lk(s->mtx);
    if (slot >= 0 && slot < (int32_t)s->slots.size() && s->slots[slot].state == 2)
        s->slots[slot].state = 0;
}

WGCP_API int32_t wgcp_set_target(wgcp_ctx *c, int32_t kind, uint64_t target, char *err, int32_t errlen)
{
    if (!c)
        return WGCP_ERROR;
    if (kind != WGCP_TARGET_MONITOR && kind != WGCP_TARGET_WINDOW) {
        set_err(err, errlen, "unknown target_kind %d", kind);
        return WGCP_ERROR;
    }
    if (!target) {
        set_err(err, errlen, "null target");
        return WGCP_ERROR;
    }
    if (kind == WGCP_TARGET_WINDOW && !IsWindow((HWND)(uintptr_t)target)) {
        set_err(err, errlen, "target is not a window");
        return WGCP_ERROR;
    }

    std::lock_guard<std::mutex> one_at_a_time(c->ctl_mtx);

    if (c->stopped) {
        set_err(err, errlen, "capture is stopped");
        return WGCP_STOPPED;
    }

    /* not started yet: there is no session to rebuild, just remember it */
    if (!c->started) {
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        c->cfg.target_kind = kind;
        c->cfg.target = target;
        InterlockedExchange(&c->source_closed, 0);
        return WGCP_OK;
    }

    {
        std::lock_guard<std::mutex> lk(c->pending_mtx);
        c->pending_kind = kind;
        c->pending_target = target;
        c->retarget_error.clear();
    }
    SetEvent(c->retarget_evt);

    /* stop_evt is manual-reset, so a stop racing with us cannot park us here */
    HANDLE waits[2] = {c->retarget_done_evt, c->stop_evt};
    if (WaitForMultipleObjects(2, waits, FALSE, INFINITE) != WAIT_OBJECT_0) {
        set_err(err, errlen, "capture stopped while retargeting");
        return WGCP_STOPPED;
    }

    std::lock_guard<std::mutex> lk(c->pending_mtx);
    if (!c->retarget_error.empty()) {
        set_err(err, errlen, "%s", c->retarget_error.c_str());
        return WGCP_ERROR;
    }
    return WGCP_OK;
}

WGCP_API void wgcp_set_src_rect(wgcp_ctx *c, int32_t x, int32_t y, int32_t w, int32_t h)
{
    if (!c)
        return;
    std::lock_guard<std::mutex> lk(c->rect_mtx);
    c->rect[0] = x;
    c->rect[1] = y;
    c->rect[2] = w;
    c->rect[3] = h;
}

WGCP_API int32_t wgcp_source_closed(wgcp_ctx *c)
{
    return (c && c->source_closed) ? 1 : 0;
}

WGCP_API void wgcp_get_stats(wgcp_ctx *c, wgcp_stats *o)
{
    if (!c || !o)
        return;
    memset(o, 0, sizeof(*o));
    o->frames_arrived = c->frames_arrived;
    o->frames_rendered = c->frames_rendered;
    o->frames_capped = c->frames_capped;
    o->readback_waits = c->readback_waits;
    o->readback_failed = c->readback_failed;
    o->min_update = c->min_update ? 1 : 0;
    const int64_t us = c->freq / 1000000 > 0 ? c->freq / 1000000 : 1;
    std::lock_guard<std::mutex> lk(c->gpu_mtx);
    o->src_width = (int32_t)c->src_w;
    o->src_height = (int32_t)c->src_h;
    o->preview_mode = c->preview_mode;
    o->preview_shared = c->preview_shared;
    o->preview_busy = c->preview_busy;
    for (size_t i = 0; i < c->streams.size() && i < WGCP_MAX_STREAMS; ++i) {
        Stream *s = c->streams[i];
        const wgcp::Pacer::Stats p = s->pacer.stats();
        o->ticks[i] = p.ticks;
        o->sent[i] = p.sent;
        o->repeats[i] = p.repeats;
        o->skipped[i] = p.skipped;
        o->forced[i] = p.forced;
        o->moves[i] = p.moves;
        o->jumps[i] = p.jumps;
        o->delay_us[i] = p.delay / us;
        o->lat_min_us[i] = p.lat_min / us;
        o->lat_max_us[i] = p.lat_max / us;
        o->read_max_us[i] = s->read_max / us;
        o->restamped[i] = p.restamped;
        o->smoothed[i] = p.smoothed;
        o->step_us[i] = p.step / us;
    }
}

WGCP_API void wgcp_stop(wgcp_ctx *c)
{
    if (!c)
        return;
    if (InterlockedCompareExchange(&c->stopped, 1, 0) != 0)
        return;
    SetEvent(c->stop_evt);
    for (auto *s : c->streams) {
        std::lock_guard<std::mutex> lk(s->mtx);
        s->cv.notify_all();
    }
    if (c->control.joinable())
        c->control.join();
}

WGCP_API void wgcp_destroy(wgcp_ctx *c)
{
    if (!c)
        return;
    wgcp_stop(c);
    {
        std::lock_guard<std::mutex> lk(c->gpu_mtx);
        for (auto *s : c->streams) {
            for (auto &sl : s->slots)
                if (sl.data)
                    _aligned_free(sl.data);
            delete s;
        }
        c->streams.clear();
        c->srv_cache.clear();
        drop_shared(c);
        c->sink = nullptr;
    }
    if (c->ready_evt)
        CloseHandle(c->ready_evt);
    if (c->stop_evt)
        CloseHandle(c->stop_evt);
    if (c->retarget_evt)
        CloseHandle(c->retarget_evt);
    if (c->retarget_done_evt)
        CloseHandle(c->retarget_done_evt);
    delete c;
}

WGCP_API int32_t wgcp_adapter_name(wgcp_ctx *c, char *buf, int32_t len)
{
    if (!c || !buf || len <= 0)
        return WGCP_ERROR;
    strncpy_s(buf, (size_t)len, c->adapter_name.c_str(), _TRUNCATE);
    return WGCP_OK;
}

WGCP_API int32_t wgcp_set_preview_sink(wgcp_ctx *c, const vsp_sink *sink, char *err, int32_t errlen)
{
    if (!c)
        return WGCP_PREVIEW_NONE;
    std::lock_guard<std::mutex> lk(c->gpu_mtx); /* no frame is in flight while we swap */
    drop_shared(c);
    c->sink = nullptr;
    c->preview_mode = WGCP_PREVIEW_NONE;
    if (!sink || c->streams.empty() || c->streams[0]->desc.format != WGCP_FMT_NV12)
        return WGCP_PREVIEW_NONE;
    int32_t reason = VSP_REFUSE_NONE;
    c->sink = sink;
    if (make_shared(c, c->streams[0], &reason, err, errlen)) {
        c->preview_mode = WGCP_PREVIEW_GPU;
        return WGCP_PREVIEW_GPU;
    }
    /* No CPU way: the preview shows no capture on this machine. When the
     * preview failed to open them it has recorded why itself. */
    if (reason != VSP_REFUSE_NONE)
        sink->refuse(sink->user, reason);
    c->sink = nullptr;
    return WGCP_PREVIEW_NONE;
}

} /* extern "C" */
