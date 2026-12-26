/*
 * vs_preview.cpp - see vs_preview.h
 *
 * Part of the Yuina VRC tools "video_stream" plugin.
 * Licensed under the GNU General Public License v2.0 or later.
 *
 * Threads and locks
 *   - The render thread owns the window, pumps its messages and is the only
 *     one that draws or presents. Everyone else parks data and sets `wake`.
 *   - The immediate context is multithread-protected, because submitters Map
 *     our CPU staging textures from their own threads.
 *   - Lock order, never reversed: dev_mtx > cpu_mtx > gpu_mtx > ov_mtx > st_mtx.
 *     A device reset takes the first three, so anything holding cpu_mtx or
 *     gpu_mtx may use the device pointer.
 */

#define VSP_EXPORTS
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX

#include "vs_preview.h"
#include "preview_hlsl.h"

#include <windows.h>
#include <d3d11_4.h>
#include <dxgi1_6.h>
#include <d3dcompiler.h>
#include <wrl/client.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

using Microsoft::WRL::ComPtr;

static const float kBackdrop[3] = {0x14 / 255.0f, 0x14 / 255.0f, 0x14 / 255.0f};
static const DWORD kLockWaitMs = 2;     /* our AcquireSync on a shared set */
static const DWORD kLatencyWaitMs = 20; /* frame-latency waitable, so a stuck DWM cannot park us */
static const int kMaxTaps = 8;
static const wchar_t kClassName[] = L"YuinaVideoStreamPreview";

static void set_err(char *buf, int32_t len, const char *fmt, ...)
{
    if (!buf || len <= 0)
        return;
    va_list ap;
    va_start(ap, fmt);
    _vsnprintf_s(buf, (size_t)len, _TRUNCATE, fmt, ap);
    va_end(ap);
}

static int64_t now_qpc(void)
{
    LARGE_INTEGER li;
    QueryPerformanceCounter(&li);
    return li.QuadPart;
}

static double qpc_ms(int64_t a, int64_t b)
{
    static const double freq = []() {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        return (double)f.QuadPart;
    }();
    return (double)(b - a) * 1000.0 / freq;
}

static int64_t luid_of(const LUID &l)
{
    return (int64_t)(((uint64_t)(uint32_t)l.HighPart << 32) | (uint64_t)l.LowPart);
}

struct CB {
    float rect[4];
    float footprint[2];
    float taps[2];
    float backdrop[4];
    float has_video;
    float has_overlay;
    float pad[2];
};

struct SharedSet {
    ComPtr<ID3D11Texture2D> y, uv;
    ComPtr<IDXGIKeyedMutex> ky, kuv;
};

struct vsp_ctx {
    /* ---- thread and window --------------------------------------- */
    std::thread thread;
    HWND hwnd = nullptr;
    HANDLE wake = nullptr;
    HANDLE ready = nullptr;
    std::atomic<bool> quit{false};
    std::atomic<bool> dirty{true};
    std::atomic<bool> shown{false};
    std::atomic<bool> clear_frame{false};
    std::atomic<uint64_t> parent{0};
    std::string create_error;

    /* ---- device (dev_mtx) ----------------------------------------- */
    std::mutex dev_mtx;
    ComPtr<ID3D11Device> dev;
    ComPtr<ID3D11Device1> dev1;
    ComPtr<ID3D11DeviceContext> ctx;
    std::string adapter_name;
    int64_t adapter_luid = 0;
    HMONITOR device_monitor = nullptr;
    bool device_failed = false;
    std::string device_error;

    /* render-thread only */
    ComPtr<IDXGISwapChain2> chain;
    HANDLE latency = nullptr;
    ComPtr<ID3D11RenderTargetView> rtv;
    UINT bw = 0, bh = 0;
    ComPtr<ID3D11VertexShader> vs;
    ComPtr<ID3D11PixelShader> ps;
    ComPtr<ID3D11SamplerState> sampler;
    ComPtr<ID3D11RasterizerState> raster;
    ComPtr<ID3D11Buffer> cbuf;
    ComPtr<ID3D11Texture2D> fy, fuv; /* our own Y/UV */
    ComPtr<ID3D11ShaderResourceView> fy_srv, fuv_srv;
    int fw = 0, fh = 0;
    bool has_frame = false;
    ComPtr<ID3D11Texture2D> ov_tex;
    ComPtr<ID3D11ShaderResourceView> ov_srv;

    /* ---- CPU way (cpu_mtx) --------------------------------------- */
    std::mutex cpu_mtx;
    ComPtr<ID3D11Texture2D> sy[2], suv[2]; /* staging, CPU write */
    int sw = 0, sh = 0;
    int cpu_write = 0, cpu_latest = -1;
    bool cpu_pending = false;
    int64_t cpu_seq = 0;
    int64_t cpu_next_qpc = 0, cpu_period_qpc = 0, cpu_slack_qpc = 0;

    /* ---- GPU way (gpu_mtx) --------------------------------------- */
    std::mutex gpu_mtx;
    SharedSet sets[2];
    HANDLE dup[4] = {nullptr, nullptr, nullptr, nullptr};
    int gw = 0, gh = 0;
    int64_t producer_luid = 0;
    bool gpu_ok = false;
    std::atomic<int> gpu_latest{-1};
    std::atomic<int> last_read{-1};
    bool gpu_pending = false;
    int64_t gpu_seq = 0;

    std::atomic<int64_t> seq{0};

    /* ---- status layer (ov_mtx) ----------------------------------- */
    std::mutex ov_mtx;
    std::vector<uint8_t> ov_buf;
    bool ov_on = false, ov_dirty = false;
    RECT ov_rect{0, 0, 0, 0};

    /* ---- counters (st_mtx) --------------------------------------- */
    std::mutex st_mtx;
    vsp_stats st{};
    double lock_wait_sum = 0.0;
    int64_t lock_waits = 0;

    vsp_sink sink{};
};

/* ------------------------------------------------------------------ */
/* device                                                              */
/* ------------------------------------------------------------------ */

static ComPtr<IDXGIAdapter1> pick_adapter(HMONITOR mon, std::string *name, int64_t *luid)
{
    ComPtr<IDXGIFactory1> factory;
    if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&factory))))
        return nullptr;
    ComPtr<IDXGIAdapter1> first, found;
    for (UINT i = 0; !found; ++i) {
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
                found = a;
                break;
            }
        }
    }
    ComPtr<IDXGIAdapter1> use = found ? found : first;
    if (use) {
        DXGI_ADAPTER_DESC1 ad{};
        if (SUCCEEDED(use->GetDesc1(&ad))) {
            char buf[256];
            WideCharToMultiByte(CP_UTF8, 0, ad.Description, -1, buf, sizeof(buf), nullptr, nullptr);
            *name = found ? std::string(buf) : std::string(buf) + " (fallback)";
            *luid = luid_of(ad.AdapterLuid);
        }
    }
    return use;
}

static bool compile(const char *entry, const char *target, ComPtr<ID3DBlob> &blob, std::string &err)
{
    ComPtr<ID3DBlob> errors;
    HRESULT hr = D3DCompile(kPreviewShader, sizeof(kPreviewShader) - 1, "vs_preview.hlsl", nullptr, nullptr, entry,
                            target, D3DCOMPILE_OPTIMIZATION_LEVEL3 | D3DCOMPILE_ENABLE_STRICTNESS, 0,
                            blob.GetAddressOf(), errors.GetAddressOf());
    if (FAILED(hr)) {
        char buf[512];
        _snprintf_s(buf, _TRUNCATE, "D3DCompile(%s) 0x%08X: %s", entry, (unsigned)hr,
                    errors ? (const char *)errors->GetBufferPointer() : "");
        err = buf;
        return false;
    }
    return true;
}

static void close_dups(vsp_ctx *c)
{
    for (auto &h : c->dup) {
        if (h)
            CloseHandle(h);
        h = nullptr;
    }
}

/* Opens our duplicated handles on the current device. Needs gpu_mtx. */
static bool open_sets(vsp_ctx *c, int32_t *reason)
{
    for (auto &s : c->sets)
        s = SharedSet{};
    c->gpu_ok = false;
    if (!c->dev1) {
        *reason = VSP_REFUSE_NO_DEVICE;
        return false;
    }
    if (c->producer_luid != c->adapter_luid) {
        *reason = VSP_REFUSE_OTHER_GPU;
        return false;
    }
    for (int i = 0; i < 2; ++i) {
        SharedSet &s = c->sets[i];
        if (FAILED(c->dev1->OpenSharedResource1(c->dup[i * 2], IID_PPV_ARGS(&s.y))) ||
            FAILED(c->dev1->OpenSharedResource1(c->dup[i * 2 + 1], IID_PPV_ARGS(&s.uv))) ||
            FAILED(s.y.As(&s.ky)) || FAILED(s.uv.As(&s.kuv))) {
            for (auto &x : c->sets)
                x = SharedSet{};
            *reason = VSP_REFUSE_OPEN_FAILED;
            return false;
        }
    }
    c->gpu_ok = true;
    *reason = VSP_REFUSE_NONE;
    return true;
}

/*
 * Creates the device (once, or again after a loss). The adapter is the one
 * driving `mon`; with no monitor we use the primary one. Takes dev_mtx, and
 * cpu_mtx + gpu_mtx while it swaps the pointer in.
 */
static bool make_device(vsp_ctx *c, HMONITOR mon)
{
    std::lock_guard<std::mutex> dl(c->dev_mtx);
    if (c->dev)
        return true;
    if (c->device_failed)
        return false;
    if (!mon)
        mon = MonitorFromPoint(POINT{0, 0}, MONITOR_DEFAULTTOPRIMARY);

    std::string name;
    int64_t luid = 0;
    ComPtr<IDXGIAdapter1> adapter = pick_adapter(mon, &name, &luid);
    ComPtr<ID3D11Device> dev;
    ComPtr<ID3D11DeviceContext> ctx;
    D3D_FEATURE_LEVEL levels[] = {D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0}, got{};
    HRESULT hr = D3D11CreateDevice(adapter.Get(), adapter ? D3D_DRIVER_TYPE_UNKNOWN : D3D_DRIVER_TYPE_HARDWARE, nullptr,
                                   D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, ARRAYSIZE(levels), D3D11_SDK_VERSION,
                                   dev.GetAddressOf(), &got, ctx.GetAddressOf());
    if (FAILED(hr)) {
        char buf[128];
        _snprintf_s(buf, _TRUNCATE, "D3D11CreateDevice 0x%08X", (unsigned)hr);
        c->device_error = buf;
        c->device_failed = true;
        return false;
    }
    ComPtr<ID3D11Multithread> mt;
    if (SUCCEEDED(ctx.As(&mt)))
        mt->SetMultithreadProtected(TRUE);
    ComPtr<ID3D11Device1> dev1;
    dev.As(&dev1);

    std::lock_guard<std::mutex> cl(c->cpu_mtx);
    std::lock_guard<std::mutex> gl(c->gpu_mtx);
    c->dev = dev;
    c->dev1 = dev1;
    c->ctx = ctx;
    c->adapter_name = name;
    c->adapter_luid = luid;
    c->device_monitor = mon;
    /* staging and shared textures belong to the old device, if any */
    for (int i = 0; i < 2; ++i) {
        c->sy[i].Reset();
        c->suv[i].Reset();
    }
    c->sw = c->sh = 0;
    c->cpu_latest = -1;
    c->cpu_pending = false;
    if (c->dup[0]) {
        int32_t reason = 0;
        open_sets(c, &reason);
        std::lock_guard<std::mutex> sl(c->st_mtx);
        c->st.gpu_refused = reason;
    }
    return true;
}

/* Render-thread pipeline objects for the current device. */
static bool make_pipeline(vsp_ctx *c)
{
    std::string err;
    ComPtr<ID3DBlob> vb, pb;
    if (!compile("VSFullscreen", "vs_5_0", vb, err) || !compile("PSPreview", "ps_5_0", pb, err)) {
        std::lock_guard<std::mutex> dl(c->dev_mtx);
        c->device_error = err;
        c->device_failed = true;
        return false;
    }
    c->dev->CreateVertexShader(vb->GetBufferPointer(), vb->GetBufferSize(), nullptr, c->vs.ReleaseAndGetAddressOf());
    c->dev->CreatePixelShader(pb->GetBufferPointer(), pb->GetBufferSize(), nullptr, c->ps.ReleaseAndGetAddressOf());

    D3D11_SAMPLER_DESC sam{};
    sam.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
    sam.AddressU = sam.AddressV = sam.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
    sam.MaxLOD = D3D11_FLOAT32_MAX;
    c->dev->CreateSamplerState(&sam, c->sampler.ReleaseAndGetAddressOf());

    D3D11_RASTERIZER_DESC rs{};
    rs.FillMode = D3D11_FILL_SOLID;
    rs.CullMode = D3D11_CULL_NONE;
    rs.DepthClipEnable = TRUE;
    c->dev->CreateRasterizerState(&rs, c->raster.ReleaseAndGetAddressOf());

    D3D11_BUFFER_DESC bd{};
    bd.ByteWidth = sizeof(CB);
    bd.Usage = D3D11_USAGE_DYNAMIC;
    bd.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    bd.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    return SUCCEEDED(c->dev->CreateBuffer(&bd, nullptr, c->cbuf.ReleaseAndGetAddressOf())) && c->vs && c->ps;
}

static void drop_render_objects(vsp_ctx *c)
{
    c->rtv.Reset();
    c->chain.Reset();
    if (c->latency)
        CloseHandle(c->latency);
    c->latency = nullptr;
    c->bw = c->bh = 0;
    c->vs.Reset();
    c->ps.Reset();
    c->sampler.Reset();
    c->raster.Reset();
    c->cbuf.Reset();
    c->fy.Reset();
    c->fuv.Reset();
    c->fy_srv.Reset();
    c->fuv_srv.Reset();
    c->fw = c->fh = 0;
    c->has_frame = false;
    c->ov_tex.Reset();
    c->ov_srv.Reset();
}

/* A lost device: throw everything away and build it again, once per loss. */
static void reset_device(vsp_ctx *c)
{
    drop_render_objects(c);
    HMONITOR mon;
    {
        std::lock_guard<std::mutex> dl(c->dev_mtx);
        std::lock_guard<std::mutex> cl(c->cpu_mtx);
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        mon = c->device_monitor;
        for (auto &s : c->sets)
            s = SharedSet{};
        c->gpu_ok = false;
        for (int i = 0; i < 2; ++i) {
            c->sy[i].Reset();
            c->suv[i].Reset();
        }
        c->sw = c->sh = 0;
        c->ctx.Reset();
        c->dev1.Reset();
        c->dev.Reset();
    }
    int64_t resets;
    {
        std::lock_guard<std::mutex> sl(c->st_mtx);
        resets = ++c->st.device_resets;
    }
    if (resets > 1) {
        /* rebuilt once already and lost again: give up (error.player_gpu_failed) */
        std::lock_guard<std::mutex> dl(c->dev_mtx);
        c->device_failed = true;
        c->device_error = "device lost again after one rebuild";
        return;
    }
    {
        std::lock_guard<std::mutex> ol(c->ov_mtx);
        if (c->ov_on) {
            c->ov_dirty = true; /* the texture is gone; upload the whole layer again */
            c->ov_rect = RECT{0, 0, VSP_OVERLAY_W, VSP_OVERLAY_H};
        }
    }
    make_device(c, mon);
}

/* ------------------------------------------------------------------ */
/* render thread                                                       */
/* ------------------------------------------------------------------ */

static bool ensure_chain(vsp_ctx *c)
{
    RECT rc{};
    GetClientRect(c->hwnd, &rc);
    const UINT w = (UINT)std::max<LONG>(1, rc.right), h = (UINT)std::max<LONG>(1, rc.bottom);
    if (c->chain && w == c->bw && h == c->bh)
        return true;
    c->rtv.Reset();
    if (!c->chain) {
        ComPtr<IDXGIDevice> dd;
        ComPtr<IDXGIAdapter> ad;
        ComPtr<IDXGIFactory2> fac;
        if (FAILED(c->dev.As(&dd)) || FAILED(dd->GetAdapter(&ad)) || FAILED(ad->GetParent(IID_PPV_ARGS(&fac))))
            return false;
        DXGI_SWAP_CHAIN_DESC1 sc{};
        sc.Width = w;
        sc.Height = h;
        sc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        sc.SampleDesc.Count = 1;
        sc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
        sc.BufferCount = 2;
        sc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
        sc.Flags = DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT;
        ComPtr<IDXGISwapChain1> ch1;
        if (FAILED(fac->CreateSwapChainForHwnd(c->dev.Get(), c->hwnd, &sc, nullptr, nullptr, &ch1)))
            return false;
        fac->MakeWindowAssociation(c->hwnd, DXGI_MWA_NO_WINDOW_CHANGES | DXGI_MWA_NO_ALT_ENTER);
        if (FAILED(ch1.As(&c->chain)))
            return false;
        c->chain->SetMaximumFrameLatency(1);
        c->latency = c->chain->GetFrameLatencyWaitableObject();
    } else if (FAILED(c->chain->ResizeBuffers(0, w, h, DXGI_FORMAT_UNKNOWN,
                                               DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT))) {
        return false;
    }
    ComPtr<ID3D11Texture2D> bb;
    if (FAILED(c->chain->GetBuffer(0, IID_PPV_ARGS(&bb))) ||
        FAILED(c->dev->CreateRenderTargetView(bb.Get(), nullptr, c->rtv.GetAddressOf())))
        return false;
    c->bw = w;
    c->bh = h;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.window_w = (int32_t)w;
    c->st.window_h = (int32_t)h;
    return true;
}

static bool ensure_frame(vsp_ctx *c, int w, int h)
{
    if (c->fy && w == c->fw && h == c->fh)
        return true;
    c->fy.Reset();
    c->fuv.Reset();
    c->fy_srv.Reset();
    c->fuv_srv.Reset();
    c->has_frame = false;
    D3D11_TEXTURE2D_DESC d{};
    d.MipLevels = 1;
    d.ArraySize = 1;
    d.SampleDesc.Count = 1;
    d.Usage = D3D11_USAGE_DEFAULT;
    d.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    d.Width = (UINT)w;
    d.Height = (UINT)h;
    d.Format = DXGI_FORMAT_R8_UNORM;
    if (FAILED(c->dev->CreateTexture2D(&d, nullptr, c->fy.GetAddressOf())))
        return false;
    d.Width = (UINT)(w / 2);
    d.Height = (UINT)(h / 2);
    d.Format = DXGI_FORMAT_R8G8_UNORM;
    if (FAILED(c->dev->CreateTexture2D(&d, nullptr, c->fuv.GetAddressOf())))
        return false;
    c->dev->CreateShaderResourceView(c->fy.Get(), nullptr, c->fy_srv.GetAddressOf());
    c->dev->CreateShaderResourceView(c->fuv.Get(), nullptr, c->fuv_srv.GetAddressOf());
    c->fw = w;
    c->fh = h;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.frame_w = w;
    c->st.frame_h = h;
    c->st.frame_resets++;
    return true;
}

/*
 * Moves the newest frame into our Y/UV. Of the two ways, the one that
 * announced last wins; the other one's pending frame is simply stale.
 * Returns true when a new frame landed.
 */
static bool take_frame(vsp_ctx *c)
{
    int64_t cpu_seq = 0, gpu_seq = 0;
    bool cpu_p, gpu_p;
    {
        std::lock_guard<std::mutex> cl(c->cpu_mtx);
        cpu_p = c->cpu_pending;
        cpu_seq = c->cpu_seq;
    }
    {
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        gpu_p = c->gpu_pending;
        gpu_seq = c->gpu_seq;
    }
    if (!cpu_p && !gpu_p)
        return false;
    const bool use_gpu = gpu_p && (!cpu_p || gpu_seq > cpu_seq);

    if (use_gpu) {
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        c->gpu_pending = false;
        if (cpu_p) {
            std::lock_guard<std::mutex> sl(c->st_mtx);
            c->st.drop_stale++;
        }
        const int set = c->gpu_latest.load();
        if (!c->gpu_ok || set < 0 || set > 1 || !ensure_frame(c, c->gw, c->gh))
            return false;
        SharedSet &s = c->sets[set];
        const int64_t t0 = now_qpc();
        HRESULT h1 = s.ky->AcquireSync(0, kLockWaitMs);
        HRESULT h2 = (h1 == S_OK) ? s.kuv->AcquireSync(0, kLockWaitMs) : E_FAIL;
        const double waited = qpc_ms(t0, now_qpc());
        if (h1 != S_OK || h2 != S_OK) {
            if (h1 == S_OK)
                s.ky->ReleaseSync(0);
            std::lock_guard<std::mutex> sl(c->st_mtx);
            c->st.lock_timeouts++;
            return false;
        }
        c->ctx->CopyResource(c->fy.Get(), s.y.Get());
        c->ctx->CopyResource(c->fuv.Get(), s.uv.Get());
        s.kuv->ReleaseSync(0);
        s.ky->ReleaseSync(0);
        c->last_read.store(set);
        std::lock_guard<std::mutex> sl(c->st_mtx);
        c->lock_wait_sum += waited;
        c->lock_waits++;
        c->st.lock_wait_max_ms = std::max(c->st.lock_wait_max_ms, waited);
        c->st.path = VSP_PATH_GPU;
    } else {
        {
            std::lock_guard<std::mutex> gl(c->gpu_mtx);
            if (gpu_p) {
                c->gpu_pending = false;
                std::lock_guard<std::mutex> sl(c->st_mtx);
                c->st.drop_stale++;
            }
        }
        std::lock_guard<std::mutex> cl(c->cpu_mtx);
        c->cpu_pending = false;
        const int i = c->cpu_latest;
        if (i < 0 || !c->sy[i] || !ensure_frame(c, c->sw, c->sh))
            return false;
        c->ctx->CopyResource(c->fy.Get(), c->sy[i].Get());
        c->ctx->CopyResource(c->fuv.Get(), c->suv[i].Get());
        std::lock_guard<std::mutex> sl(c->st_mtx);
        c->st.path = VSP_PATH_CPU;
    }
    c->has_frame = true;
    return true;
}

static void take_overlay(vsp_ctx *c, bool *on)
{
    std::lock_guard<std::mutex> ol(c->ov_mtx);
    *on = c->ov_on;
    if (!c->ov_on || !c->ov_dirty)
        return;
    if (!c->ov_tex) {
        D3D11_TEXTURE2D_DESC d{};
        d.Width = VSP_OVERLAY_W;
        d.Height = VSP_OVERLAY_H;
        d.MipLevels = 0; /* the full chain */
        d.ArraySize = 1;
        d.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_DEFAULT;
        d.BindFlags = D3D11_BIND_SHADER_RESOURCE | D3D11_BIND_RENDER_TARGET;
        d.MiscFlags = D3D11_RESOURCE_MISC_GENERATE_MIPS;
        if (FAILED(c->dev->CreateTexture2D(&d, nullptr, c->ov_tex.GetAddressOf())) ||
            FAILED(c->dev->CreateShaderResourceView(c->ov_tex.Get(), nullptr, c->ov_srv.GetAddressOf()))) {
            c->ov_tex.Reset();
            c->ov_srv.Reset();
            *on = false;
            return;
        }
        c->ov_rect = RECT{0, 0, VSP_OVERLAY_W, VSP_OVERLAY_H}; /* a new texture needs everything */
    }
    const RECT &r = c->ov_rect;
    D3D11_BOX box{(UINT)r.left, (UINT)r.top, 0, (UINT)r.right, (UINT)r.bottom, 1};
    const uint8_t *src = c->ov_buf.data() + ((size_t)r.top * VSP_OVERLAY_W + (size_t)r.left) * 4;
    c->ctx->UpdateSubresource(c->ov_tex.Get(), 0, &box, src, VSP_OVERLAY_W * 4, 0);
    c->ctx->GenerateMips(c->ov_srv.Get());
    c->ov_dirty = false;
    c->ov_rect = RECT{0, 0, 0, 0};
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.overlay_uploads++;
}

/* The video keeps its aspect inside the window; with none yet, 16:9. */
static void video_rect(vsp_ctx *c, float out[4])
{
    const double vw = c->has_frame ? (double)c->fw : 16.0, vh = c->has_frame ? (double)c->fh : 9.0;
    const double sc = std::min((double)c->bw / vw, (double)c->bh / vh);
    const double w = std::floor(vw * sc + 0.5), h = std::floor(vh * sc + 0.5);
    const double x = std::floor(((double)c->bw - w) / 2.0), y = std::floor(((double)c->bh - h) / 2.0);
    out[0] = (float)x;
    out[1] = (float)y;
    out[2] = (float)(x + w);
    out[3] = (float)(y + h);
}

static void render(vsp_ctx *c)
{
    {
        std::lock_guard<std::mutex> dl(c->dev_mtx);
        if (c->device_failed)
            return;
    }
    if (!c->dev) {
        const uint64_t p = c->parent.load();
        if (!make_device(c, p ? MonitorFromWindow((HWND)(uintptr_t)p, MONITOR_DEFAULTTONEAREST) : nullptr))
            return;
    }
    if (!c->ps && !make_pipeline(c))
        return;

    if (c->clear_frame.exchange(false))
        c->has_frame = false;
    const bool fresh = take_frame(c);
    bool ov_on = false;
    take_overlay(c, &ov_on);

    if (!c->shown.load() || !c->parent.load())
        return; /* keep the newest frame, draw when we are on screen */
    if (!ensure_chain(c)) {
        reset_device(c);
        return;
    }
    if (c->latency)
        WaitForSingleObjectEx(c->latency, kLatencyWaitMs, TRUE);

    CB cb{};
    video_rect(c, cb.rect);
    const float rw = std::max(1.0f, cb.rect[2] - cb.rect[0]), rh = std::max(1.0f, cb.rect[3] - cb.rect[1]);
    cb.footprint[0] = 1.0f / rw;
    cb.footprint[1] = 1.0f / rh;
    if (c->has_frame) {
        /* each bilinear read covers 2 source texels */
        const float kx = (float)c->fw / rw, ky = (float)c->fh / rh;
        cb.taps[0] = (float)std::min(kMaxTaps, std::max(1, (int)std::ceil(kx / 2.0f)));
        cb.taps[1] = (float)std::min(kMaxTaps, std::max(1, (int)std::ceil(ky / 2.0f)));
    } else {
        cb.taps[0] = cb.taps[1] = 1.0f;
    }
    cb.backdrop[0] = kBackdrop[0];
    cb.backdrop[1] = kBackdrop[1];
    cb.backdrop[2] = kBackdrop[2];
    cb.backdrop[3] = 1.0f;
    cb.has_video = c->has_frame ? 1.0f : 0.0f;
    cb.has_overlay = (ov_on && c->ov_srv) ? 1.0f : 0.0f;
    D3D11_MAPPED_SUBRESOURCE m{};
    if (SUCCEEDED(c->ctx->Map(c->cbuf.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &m))) {
        memcpy(m.pData, &cb, sizeof(cb));
        c->ctx->Unmap(c->cbuf.Get(), 0);
    }

    ID3D11ShaderResourceView *srvs[3] = {c->has_frame ? c->fy_srv.Get() : nullptr,
                                          c->has_frame ? c->fuv_srv.Get() : nullptr,
                                          cb.has_overlay > 0.5f ? c->ov_srv.Get() : nullptr};
    D3D11_VIEWPORT vp{0.0f, 0.0f, (FLOAT)c->bw, (FLOAT)c->bh, 0.0f, 1.0f};
    c->ctx->OMSetRenderTargets(1, c->rtv.GetAddressOf(), nullptr);
    c->ctx->RSSetViewports(1, &vp);
    c->ctx->RSSetState(c->raster.Get());
    c->ctx->IASetInputLayout(nullptr);
    c->ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    c->ctx->VSSetShader(c->vs.Get(), nullptr, 0);
    c->ctx->PSSetShader(c->ps.Get(), nullptr, 0);
    c->ctx->PSSetSamplers(0, 1, c->sampler.GetAddressOf());
    c->ctx->PSSetConstantBuffers(0, 1, c->cbuf.GetAddressOf());
    c->ctx->PSSetShaderResources(0, 3, srvs);
    c->ctx->OMSetBlendState(nullptr, nullptr, 0xffffffff);
    c->ctx->Draw(3, 0);
    ID3D11ShaderResourceView *none[3] = {nullptr, nullptr, nullptr};
    c->ctx->PSSetShaderResources(0, 3, none);

    const int64_t t0 = now_qpc();
    HRESULT hr = c->chain->Present(0, 0);
    const double took = qpc_ms(t0, now_qpc());
    {
        std::lock_guard<std::mutex> sl(c->st_mtx);
        c->st.presents++;
        if (fresh)
            c->st.presents_new++;
        c->st.present_max_ms = std::max(c->st.present_max_ms, took);
    }
    if (hr == DXGI_ERROR_DEVICE_REMOVED || hr == DXGI_ERROR_DEVICE_RESET) {
        reset_device(c);
        c->dirty = true;
    }
}

static LRESULT CALLBACK wndproc(HWND h, UINT msg, WPARAM wp, LPARAM lp)
{
    vsp_ctx *c = (vsp_ctx *)GetWindowLongPtrW(h, GWLP_USERDATA);
    switch (msg) {
    case WM_ERASEBKGND:
        return 1; /* no background: we paint every pixel ourselves */
    case WM_PAINT:
        ValidateRect(h, nullptr);
        if (c)
            c->dirty = true;
        return 0;
    case WM_SIZE:
        if (c)
            c->dirty = true;
        return 0;
    case WM_CLOSE:
        DestroyWindow(h);
        return 0;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(h, msg, wp, lp);
}

static void thread_main(vsp_ctx *c)
{
    static std::once_flag once;
    std::call_once(once, []() {
        WNDCLASSEXW wc{};
        wc.cbSize = sizeof(wc);
        wc.style = CS_HREDRAW | CS_VREDRAW;
        wc.lpfnWndProc = wndproc;
        wc.hInstance = GetModuleHandleW(nullptr);
        wc.lpszClassName = kClassName;
        RegisterClassExW(&wc);
    });
    /* off screen until attached; never takes input (behaviour_preview.md §1.3) */
    c->hwnd = CreateWindowExW(WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, kClassName, L"Video Streaming - preview",
                              WS_POPUP | WS_CLIPSIBLINGS | WS_DISABLED, -32000, -32000, 640, 360, nullptr, nullptr,
                              GetModuleHandleW(nullptr), nullptr);
    if (!c->hwnd) {
        char buf[64];
        _snprintf_s(buf, _TRUNCATE, "CreateWindowExW %lu", GetLastError());
        c->create_error = buf;
        SetEvent(c->ready);
        return;
    }
    SetWindowLongPtrW(c->hwnd, GWLP_USERDATA, (LONG_PTR)c);
    SetEvent(c->ready);

    MSG msg;
    while (!c->quit.load()) {
        MsgWaitForMultipleObjectsEx(1, &c->wake, INFINITE, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            if (msg.message == WM_QUIT) {
                c->quit = true;
                break;
            }
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        if (c->quit.load())
            break;
        if (c->dirty.exchange(false))
            render(c);
    }
    drop_render_objects(c);
    c->hwnd = nullptr;
}

static void poke(vsp_ctx *c)
{
    c->dirty = true;
    SetEvent(c->wake);
}

/* ------------------------------------------------------------------ */
/* the CPU way: an image (the standby screen, a still) uploaded once    */
/* ------------------------------------------------------------------ */

static bool ensure_staging(vsp_ctx *c, int w, int h)
{
    if (c->sy[0] && w == c->sw && h == c->sh)
        return true;
    D3D11_TEXTURE2D_DESC d{};
    d.MipLevels = 1;
    d.ArraySize = 1;
    d.SampleDesc.Count = 1;
    d.Usage = D3D11_USAGE_STAGING;
    d.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    for (int i = 0; i < 2; ++i) {
        c->sy[i].Reset();
        c->suv[i].Reset();
        d.Width = (UINT)w;
        d.Height = (UINT)h;
        d.Format = DXGI_FORMAT_R8_UNORM;
        if (FAILED(c->dev->CreateTexture2D(&d, nullptr, c->sy[i].GetAddressOf())))
            return false;
        d.Width = (UINT)(w / 2);
        d.Height = (UINT)(h / 2);
        d.Format = DXGI_FORMAT_R8G8_UNORM;
        if (FAILED(c->dev->CreateTexture2D(&d, nullptr, c->suv[i].GetAddressOf())))
            return false;
    }
    c->sw = w;
    c->sh = h;
    c->cpu_latest = -1;
    return true;
}

static bool write_plane(ID3D11DeviceContext *ctx, ID3D11Texture2D *tex, const uint8_t *src, int stride, int rows,
                        int row_bytes)
{
    D3D11_MAPPED_SUBRESOURCE m{};
    if (FAILED(ctx->Map(tex, 0, D3D11_MAP_WRITE, 0, &m)))
        return false;
    uint8_t *dst = (uint8_t *)m.pData;
    for (int y = 0; y < rows; ++y)
        memcpy(dst + (size_t)y * m.RowPitch, src + (size_t)y * stride, (size_t)row_bytes);
    ctx->Unmap(tex, 0);
    return true;
}

static int32_t submit(vsp_ctx *c, const uint8_t *nv12, int32_t w, int32_t h, int32_t stride)
{
    if (!nv12 || w < 2 || h < 2 || (w & 1) || (h & 1) || stride < w)
        return VSP_ERROR;
    const int64_t now = now_qpc();
    {
        /* At most 60 a second. On time, the deadline advances by one period
         * (it carries over, so the average holds); late, it restarts one
         * period from now, so a burst after a gap cannot slip two through.
         * A quarter period of slack keeps a 60fps source with jitter from
         * losing frames. */
        std::lock_guard<std::mutex> cl(c->cpu_mtx);
        if (c->cpu_next_qpc != 0 && now < c->cpu_next_qpc - c->cpu_slack_qpc) {
            std::lock_guard<std::mutex> sl(c->st_mtx);
            c->st.drop_limit++;
            return VSP_DROPPED;
        }
        c->cpu_next_qpc = (c->cpu_next_qpc == 0)
                              ? now + c->cpu_period_qpc
                              : std::max(c->cpu_next_qpc + c->cpu_period_qpc, now + c->cpu_period_qpc - c->cpu_slack_qpc);
    }
    if (!c->dev) {
        const uint64_t p = c->parent.load();
        if (!make_device(c, p ? MonitorFromWindow((HWND)(uintptr_t)p, MONITOR_DEFAULTTONEAREST) : nullptr))
            return VSP_ERROR;
    }
    {
        std::lock_guard<std::mutex> cl(c->cpu_mtx);
        if (!c->dev || !ensure_staging(c, w, h))
            return VSP_ERROR;
        const int i = c->cpu_write;
        if (!write_plane(c->ctx.Get(), c->sy[i].Get(), nv12, stride, h, w) ||
            !write_plane(c->ctx.Get(), c->suv[i].Get(), nv12 + (size_t)stride * h, stride, h / 2, w))
            return VSP_ERROR;
        c->cpu_latest = i;
        c->cpu_write = i ^ 1;
        c->cpu_seq = ++c->seq;
        std::lock_guard<std::mutex> sl(c->st_mtx);
        if (c->cpu_pending)
            c->st.drop_stale++;
        c->cpu_pending = true;
        c->st.cpu_frames++;
    }
    poke(c);
    return VSP_OK;
}

/* ------------------------------------------------------------------ */
/* the GPU way (vsp_sink)                                              */
/* ------------------------------------------------------------------ */

static int32_t sink_open(void *user, int32_t w, int32_t h, void *const handles[4], int64_t luid)
{
    vsp_ctx *c = (vsp_ctx *)user;
    if (!c->dev) {
        const uint64_t p = c->parent.load();
        make_device(c, p ? MonitorFromWindow((HWND)(uintptr_t)p, MONITOR_DEFAULTTONEAREST) : nullptr);
    }
    int32_t reason = VSP_REFUSE_NO_DEVICE;
    bool ok = false;
    {
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        close_dups(c);
        const HANDLE me = GetCurrentProcess();
        bool dup_ok = true;
        for (int i = 0; i < 4; ++i)
            dup_ok = dup_ok && DuplicateHandle(me, (HANDLE)handles[i], me, &c->dup[i], 0, FALSE, DUPLICATE_SAME_ACCESS);
        c->gw = w;
        c->gh = h;
        c->producer_luid = luid;
        c->gpu_latest = -1;
        c->last_read = -1;
        c->gpu_pending = false;
        if (dup_ok) {
            ok = open_sets(c, &reason);
        } else {
            close_dups(c);
            reason = VSP_REFUSE_OPEN_FAILED;
        }
    }
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.gpu_refused = reason;
    return ok ? 1 : 0;
}

static void sink_refuse(void *user, int32_t reason)
{
    vsp_ctx *c = (vsp_ctx *)user;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.gpu_refused = reason;
}

static int32_t sink_last_read(void *user)
{
    return ((vsp_ctx *)user)->last_read.load();
}

static void sink_published(void *user, int32_t set, int64_t, int64_t)
{
    vsp_ctx *c = (vsp_ctx *)user;
    {
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        c->gpu_latest = set;
        c->gpu_seq = ++c->seq;
        std::lock_guard<std::mutex> sl(c->st_mtx);
        if (c->gpu_pending)
            c->st.drop_stale++;
        c->gpu_pending = true;
        c->st.gpu_frames++;
    }
    poke(c);
}

static void sink_busy(void *user)
{
    vsp_ctx *c = (vsp_ctx *)user;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.drop_busy++;
}

/* ------------------------------------------------------------------ */
/* API                                                                 */
/* ------------------------------------------------------------------ */

extern "C" {

VSP_API vsp_ctx *vsp_create(char *err, int32_t errlen)
{
    vsp_ctx *c = new vsp_ctx();
    c->ov_buf.assign((size_t)VSP_OVERLAY_W * VSP_OVERLAY_H * 4, 0);
    LARGE_INTEGER f;
    QueryPerformanceFrequency(&f);
    c->cpu_period_qpc = f.QuadPart / VSP_CPU_MAX_FPS;
    c->cpu_slack_qpc = c->cpu_period_qpc / 4;
    c->sink.user = c;
    c->sink.open = sink_open;
    c->sink.refuse = sink_refuse;
    c->sink.last_read = sink_last_read;
    c->sink.published = sink_published;
    c->sink.busy = sink_busy;
    c->wake = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    c->ready = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    c->thread = std::thread(thread_main, c);
    WaitForSingleObject(c->ready, INFINITE);
    if (!c->hwnd) {
        set_err(err, errlen, "%s", c->create_error.c_str());
        c->quit = true;
        if (c->thread.joinable())
            c->thread.join();
        CloseHandle(c->wake);
        CloseHandle(c->ready);
        delete c;
        return nullptr;
    }
    return c;
}

VSP_API void vsp_destroy(vsp_ctx *c)
{
    if (!c)
        return;
    /* WM_CLOSE -> DestroyWindow -> WM_QUIT ends the loop on its own thread */
    if (c->hwnd)
        PostMessageW(c->hwnd, WM_CLOSE, 0, 0);
    else
        c->quit = true;
    SetEvent(c->wake);
    if (c->thread.joinable())
        c->thread.join();
    {
        std::lock_guard<std::mutex> gl(c->gpu_mtx);
        for (auto &s : c->sets)
            s = SharedSet{};
        close_dups(c);
    }
    CloseHandle(c->wake);
    CloseHandle(c->ready);
    delete c;
}

VSP_API void vsp_attach(vsp_ctx *c, uint64_t parent)
{
    if (!c || !c->hwnd || !parent || c->parent.load() == parent)
        return;
    HWND h = c->hwnd;
    LONG_PTR style = GetWindowLongPtrW(h, GWL_STYLE);
    style = (style & ~(LONG_PTR)(WS_POPUP | WS_CAPTION | WS_THICKFRAME)) | WS_CHILD;
    SetWindowLongPtrW(h, GWL_STYLE, style);
    SetParent(h, (HWND)(uintptr_t)parent);
    c->parent = parent;
    if (!c->dev)
        make_device(c, MonitorFromWindow((HWND)(uintptr_t)parent, MONITOR_DEFAULTTONEAREST));
    poke(c);
}

VSP_API void vsp_place(vsp_ctx *c, int32_t l, int32_t t, int32_t r, int32_t b, int32_t cl, int32_t ct, int32_t cr,
                       int32_t cb)
{
    if (!c || !c->hwnd)
        return;
    SetWindowPos(c->hwnd, HWND_TOP, l, t, std::max(1, r - l), std::max(1, b - t), SWP_NOACTIVATE);
    /* keep only the visible part; Windows owns the region afterwards */
    HRGN rgn = CreateRectRgn(cl - l, ct - t, cr - l, cb - t);
    SetWindowRgn(c->hwnd, rgn, TRUE);
    poke(c);
}

VSP_API void vsp_show(vsp_ctx *c, int32_t shown)
{
    if (!c || !c->hwnd)
        return;
    const bool want = shown != 0;
    if (c->shown.exchange(want) == want)
        return;
    ShowWindow(c->hwnd, want ? SW_SHOWNA : SW_HIDE);
    poke(c);
}

VSP_API uint64_t vsp_hwnd(vsp_ctx *c)
{
    return c ? (uint64_t)(uintptr_t)c->hwnd : 0;
}

VSP_API int32_t vsp_submit_nv12(vsp_ctx *c, const uint8_t *nv12, int32_t w, int32_t h, int32_t stride)
{
    return c ? submit(c, nv12, w, h, stride) : VSP_ERROR;
}

VSP_API const vsp_sink *vsp_gpu_sink(vsp_ctx *c)
{
    return c ? &c->sink : nullptr;
}

VSP_API void vsp_clear_frame(vsp_ctx *c)
{
    if (!c)
        return;
    c->clear_frame = true;
    poke(c);
}

VSP_API void vsp_update_overlay(vsp_ctx *c, const uint8_t *bgra, int32_t stride, int32_t x, int32_t y, int32_t w,
                                int32_t h)
{
    if (!c || !bgra)
        return;
    const int x0 = std::max(0, x), y0 = std::max(0, y);
    const int x1 = std::min(VSP_OVERLAY_W, x + w), y1 = std::min(VSP_OVERLAY_H, y + h);
    if (x1 <= x0 || y1 <= y0)
        return;
    {
        std::lock_guard<std::mutex> ol(c->ov_mtx);
        for (int row = y0; row < y1; ++row)
            memcpy(c->ov_buf.data() + ((size_t)row * VSP_OVERLAY_W + x0) * 4,
                   bgra + (size_t)(row - y) * stride + (size_t)(x0 - x) * 4, (size_t)(x1 - x0) * 4);
        RECT &r = c->ov_rect;
        if (r.right <= r.left || r.bottom <= r.top) {
            r = RECT{x0, y0, x1, y1};
        } else {
            r.left = std::min<LONG>(r.left, x0);
            r.top = std::min<LONG>(r.top, y0);
            r.right = std::max<LONG>(r.right, x1);
            r.bottom = std::max<LONG>(r.bottom, y1);
        }
        c->ov_on = true;
        c->ov_dirty = true;
    }
    std::lock_guard<std::mutex> sl(c->st_mtx);
    c->st.overlay_on = 1;
    poke(c);
}

VSP_API void vsp_set_overlay(vsp_ctx *c, const uint8_t *bgra, int32_t stride)
{
    vsp_update_overlay(c, bgra, stride, 0, 0, VSP_OVERLAY_W, VSP_OVERLAY_H);
}

VSP_API void vsp_clear_overlay(vsp_ctx *c)
{
    if (!c)
        return;
    {
        std::lock_guard<std::mutex> ol(c->ov_mtx);
        if (!c->ov_on)
            return;
        c->ov_on = false;
    }
    {
        std::lock_guard<std::mutex> sl(c->st_mtx);
        c->st.overlay_on = 0;
    }
    poke(c);
}

VSP_API void vsp_get_stats(vsp_ctx *c, vsp_stats *o)
{
    if (!c || !o)
        return;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    *o = c->st;
    o->lock_wait_avg_ms = c->lock_waits ? c->lock_wait_sum / (double)c->lock_waits : 0.0;
}

VSP_API void vsp_reset_stats(vsp_ctx *c)
{
    if (!c)
        return;
    std::lock_guard<std::mutex> sl(c->st_mtx);
    const vsp_stats keep = c->st;
    c->st = vsp_stats{};
    c->st.path = keep.path;
    c->st.gpu_refused = keep.gpu_refused;
    c->st.frame_w = keep.frame_w;
    c->st.frame_h = keep.frame_h;
    c->st.window_w = keep.window_w;
    c->st.window_h = keep.window_h;
    c->st.overlay_on = keep.overlay_on;
    c->lock_wait_sum = 0.0;
    c->lock_waits = 0;
}

VSP_API int32_t vsp_adapter_name(vsp_ctx *c, char *buf, int32_t len)
{
    if (!c || !buf || len <= 0)
        return VSP_ERROR;
    std::lock_guard<std::mutex> dl(c->dev_mtx);
    strncpy_s(buf, (size_t)len, c->adapter_name.c_str(), _TRUNCATE);
    return VSP_OK;
}

VSP_API int32_t vsp_error(vsp_ctx *c, char *buf, int32_t len)
{
    if (!c)
        return VSP_ERR_GPU_FAILED;
    std::lock_guard<std::mutex> dl(c->dev_mtx);
    if (buf && len > 0)
        strncpy_s(buf, (size_t)len, c->device_error.c_str(), _TRUNCATE);
    return c->device_failed ? VSP_ERR_GPU_FAILED : VSP_ERR_NONE;
}

} /* extern "C" */
