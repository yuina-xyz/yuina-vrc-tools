/* HLSL for the preview window (vs_preview.cpp), compiled at startup with D3DCompile.
 *
 * One pass does everything (behaviour_preview.md §1.3):
 *   1. read our Y (R8) / UV (R8G8) textures and undo BT.709 limited range
 *   2. scale to the window. Downscaling takes more taps as the ratio grows:
 *      each output pixel covers `footprint` of the source, and we fill that
 *      footprint with taps x taps bilinear reads (each one already averages
 *      2x2 texels), so 4K -> 640 wide is 3x3 and does not alias.
 *      Upscaling is a single bilinear read (taps = 1).
 *   3. lay the status layer over it, premultiplied, read trilinearly from its
 *      mip chain (it is 1920x1080 and usually drawn much smaller).
 */
#pragma once

static const char kPreviewShader[] = R"HLSL(

Texture2D    texY   : register(t0);
Texture2D    texUV  : register(t1);
Texture2D    texOv  : register(t2);
SamplerState lin    : register(s0);

cbuffer CB0 : register(b0)
{
    float4 rect;       // video rectangle in target pixels: left, top, right, bottom
    float2 footprint;  // one target pixel, in source uv
    float2 taps;       // reads per axis, 1..8
    float4 backdrop;   // rgb
    float  hasVideo;
    float  hasOverlay;
    float2 cbPad;
};

struct VSOut {
    float4 pos : SV_Position;
    float2 uv  : TEXCOORD0;
};

VSOut VSFullscreen(uint id : SV_VertexID)
{
    float2 t = float2((id << 1) & 2, id & 2);
    VSOut o;
    o.uv  = t;
    o.pos = float4(t * float2(2.0, -2.0) + float2(-1.0, 1.0), 0.0, 1.0);
    return o;
}

// BT.709, limited range (16-235 / 16-240): what every source hands the encoder.
float3 yuv_to_rgb(float y, float2 c)
{
    float yy = (y * 255.0 - 16.0) / 219.0;
    float cb = (c.x * 255.0 - 128.0) / 224.0;
    float cr = (c.y * 255.0 - 128.0) / 224.0;
    return saturate(float3(yy + 1.5748 * cr,
                           yy - 0.187324 * cb - 0.468124 * cr,
                           yy + 1.8556 * cb));
}

float4 PSPreview(VSOut i) : SV_Target
{
    float2 p  = i.pos.xy;
    float2 uv = (p - rect.xy) / max(rect.zw - rect.xy, float2(1.0, 1.0));
    bool inside = p.x >= rect.x && p.x < rect.z && p.y >= rect.y && p.y < rect.w;

    // sampled before any branch: Sample() needs derivatives from the whole quad
    float4 ov = texOv.Sample(lin, saturate(uv));

    float3 col = backdrop.rgb;
    if (inside && hasVideo > 0.5) {
        int nx = (int)taps.x;
        int ny = (int)taps.y;
        float  ys = 0.0;
        float2 cs = float2(0.0, 0.0);
        [loop] for (int a = 0; a < ny; ++a) {
            [loop] for (int b = 0; b < nx; ++b) {
                float2 o = (float2((b + 0.5) / nx, (a + 0.5) / ny) - 0.5) * footprint;
                float2 q = uv + o;
                ys += texY.SampleLevel(lin, q, 0).r;
                cs += texUV.SampleLevel(lin, q, 0).rg;
            }
        }
        float n = (float)(nx * ny);
        col = yuv_to_rgb(ys / n, cs / n);
    }
    if (inside && hasOverlay > 0.5)
        col = ov.rgb + col * (1.0 - ov.a);
    return float4(col, 1.0);
}

)HLSL";
