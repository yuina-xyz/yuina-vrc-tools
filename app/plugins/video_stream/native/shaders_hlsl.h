/* HLSL for the scale + color-conversion passes, compiled at startup with D3DCompile.
 *
 * Scaling strategy: one pass from the source size straight to the output size,
 * no intermediate textures (behaviour_capture.md §4).
 *   Each output pixel averages the area of the source it covers. The area is
 *   sampled with a grid of bilinear taps no more than 2 source texels apart, and
 *   one bilinear tap halfway between four texels IS the exact average of those
 *   four, so at an integer ratio the grid is an exact box filter (8K->1080p is
 *   2x2 taps = the exact 4x4 average) and at any other ratio it still reads
 *   every texel under the footprint. Nothing is skipped, so nothing aliases.
 *   Upscaling and ratios under 2 take a single bilinear tap; 1:1 lands on the
 *   texel centre and copies it.
 * The footprint is per axis, so a source whose aspect ratio differs from the
 * output (a portrait window in a 16:9 stream) is filtered just as well.
 *
 * Cropping: the passes read the capture texture itself, not a copy of the
 * cropped rectangle. srcMap maps the viewport's 0..1 uv onto the rectangle, and
 * every tap is clamped to the rectangle's edge texel centres, so the texels just
 * outside it (window border, the browser's toolbar) never bleed in. That is the
 * same result the clamp sampler gave on an exact-size copy.
 */
#pragma once

static const char kShaderSource[] = R"HLSL(

Texture2D    srcTex   : register(t0);
SamplerState linClamp : register(s0);

cbuffer CB0 : register(b0)
{
    float4 lumaFoot;    // xy = one output pixel's footprint in source uv, zw = taps per axis
    float4 chromaFoot;  // the same for the half-resolution chroma plane
    float4 yCoef;       // rgb = matrix row, w = offset
    float4 uCoef;
    float4 vCoef;
    float4 srcMap;      // xy = rectangle's top-left in texture uv, zw = its size in texture uv
    float4 srcClamp;    // xy = first texel centre, zw = last texel centre, in texture uv
};

struct VSOut {
    float4 pos : SV_Position;
    float2 uv  : TEXCOORD0;
};

// Fullscreen triangle. uv is 0..1 across the *viewport*, which is what makes
// letterboxing free: we just shrink the viewport and the clear colour shows through.
VSOut VSFullscreen(uint id : SV_VertexID)
{
    float2 t = float2((id << 1) & 2, id & 2);
    VSOut o;
    o.uv  = t;
    o.pos = float4(t * float2(2.0, -2.0) + float2(-1.0, 1.0), 0.0, 1.0);
    return o;
}

// One bilinear tap at a point given in the rectangle's 0..1 uv.
float3 Tap(float2 uv)
{
    float2 t = clamp(srcMap.xy + uv * srcMap.zw, srcClamp.xy, srcClamp.zw);
    return srcTex.SampleLevel(linClamp, t, 0).rgb;
}

// Average of the source area under one output pixel (see the header comment).
float3 AreaSample(float2 uv, float4 foot)
{
    int nx = (int)foot.z;
    int ny = (int)foot.w;
    if (nx <= 1 && ny <= 1)
        return Tap(uv);
    float3 acc = 0;
    [loop] for (int j = 0; j < ny; ++j) {
        float oy = ((j + 0.5) / ny - 0.5) * foot.y;
        [loop] for (int i = 0; i < nx; ++i) {
            float ox = ((i + 0.5) / nx - 0.5) * foot.x;
            acc += Tap(uv + float2(ox, oy));
        }
    }
    return acc / (float)(nx * ny);
}

// BGRA out (the one-off grab that finds the preview frame).
float4 PSCopy(VSOut i) : SV_Target
{
    return float4(AreaSample(i.uv, lumaFoot), 1.0);
}

// Luma, R8 out.
float PSLuma(VSOut i) : SV_Target
{
    float3 c = AreaSample(i.uv, lumaFoot);
    return dot(c, yCoef.rgb) + yCoef.w;
}

// Chroma, R8G8 out at half resolution. Its footprint covers the 2x2 luma pixels.
float2 PSChroma(VSOut i) : SV_Target
{
    float3 c = AreaSample(i.uv, chromaFoot);
    return float2(dot(c, uCoef.rgb) + uCoef.w,
                  dot(c, vCoef.rgb) + vCoef.w);
}

)HLSL";
