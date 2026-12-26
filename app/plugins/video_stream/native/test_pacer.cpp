/*
 * test_pacer.cpp - drives pacer.h with made-up timestamps
 * (doc_v2/standard_plugins/video_stream/behaviour_pacing.md §6).
 *
 * Part of the Yuina VRC tools "video_stream" plugin (GPL-2.0-or-later).
 * build.cmd builds and runs it before the DLLs; a failed check stops the build.
 *
 * The simulation: frames get a WGC-like timestamp ts (a steady rate plus a
 * little jitter) and arrive ts + latency later; like real WGC, the latency may
 * be negative (the timestamp is the vsync the frame will be shown at). The
 * transfer role ticks on an ideal grid and calls in 0..3 ms late, like a
 * Python thread. Before each tick every frame that has arrived by the call is
 * handed to the pacer.
 *
 * "late" counts frames sent more than one tick after they were surely there
 * (timestamp + the largest latency the case can produce).
 */

#include "pacer.h"

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <random>
#include <vector>

using wgcp::Pacer;

static const int64_t F = 10000000; /* QPC ticks a second (10 MHz, as on most PCs) */

static int64_t ms(double v) { return (int64_t)(v * F / 1000.0); }

struct Case {
    const char *name;
    double src_fps;     /* capture rate */
    double out_fps;     /* stream rate  */
    double seconds = 10;
    double phase_ms = 0;    /* where the frames sit against the tick grid */
    double ts_jit_ms = 0.1; /* +- on the WGC timestamp */
    double lat_ms = 2.0, lat_jit_ms = 2.0; /* arrival latency: lat .. lat + jit */
    double call_jit_ms = 3.0;              /* the tick call is 0..this late */
    double spike_rate = 0;                 /* share of frames with +spike_ms latency */
    double spike_ms = 10;
    double stop_at = -1;                   /* frames stop here (seconds) */
    double grid_shift_at = -1;             /* the tick grid jumps here (seconds) */
    bool bad_ts = false;                   /* WGC timestamps unusable (0) */
    double pause_from = -1, pause_to = -1; /* no ticks asked for in between (an image is sent) */
    double mis_stamp = 0;                  /* share of frames stamped with the previous vsync (whole monitor) */
    double vsync_hz = 0;                   /* a player drawing by its own clock: ts is the next vsync after */
    double present_jit_ms = 0;             /* ... its frame time +- this */
    double writer_lag_ms = 0;              /* the writer calls this late all along (held up by a full pipe) */
};

struct Result {
    int64_t ticks = 0, sent = 0, repeats = 0, skipped = 0, forced = 0, jumps = 0, moves = 0;
    int64_t double_repeat = 0, double_send = 0; /* pattern breaks for a half-rate source */
    int64_t late_hold = 0;                      /* sent later than one tick after it was surely there */
    int64_t cadence_bad = 0;                    /* gaps between sends off the even pattern (see run()) */
    int64_t max_hold = 0;                       /* tick - timestamp, QPC */
    bool last_frame_sent = true;
    int64_t delay = 0;
    int64_t smoothed = 0, step = 0;
};

static Result run(const Case &c, double warmup = 1.0)
{
    std::mt19937 rng(12345);
    std::uniform_real_distribution<double> u(0.0, 1.0);

    const int64_t I = (int64_t)(F / c.out_fps);
    const int64_t Is = (int64_t)(F / c.src_fps);
    const int64_t t0 = F; /* start one second in */
    const int64_t end = t0 + (int64_t)(c.seconds * F);

    /* all frames up front */
    struct Src {
        int64_t ts, arrived;
    };
    std::vector<Src> frames;
    for (int64_t n = 0;; ++n) {
        const int64_t ideal = t0 + ms(c.phase_ms) + (int64_t)((double)n * F / c.src_fps);
        if (ideal > end)
            break;
        if (c.stop_at >= 0 && ideal > t0 + (int64_t)(c.stop_at * F))
            break;
        int64_t ts = ideal + ms((u(rng) * 2 - 1) * c.ts_jit_ms);
        if (c.vsync_hz > 0) {
            /* presented at its frame time give or take, shown at the next vsync */
            const int64_t V = (int64_t)(F / c.vsync_hz);
            const int64_t shown = ideal + ms((u(rng) * 2 - 1) * c.present_jit_ms);
            ts = t0 + ((shown - t0) + V - 1) / V * V;
            if (!frames.empty() && ts <= frames.back().ts)
                ts = frames.back().ts + V; /* one frame per vsync */
        }
        double lat = c.lat_ms + u(rng) * c.lat_jit_ms;
        if (c.spike_rate > 0 && u(rng) < c.spike_rate)
            lat += c.spike_ms;
        int64_t arrived = ts + ms(lat);
        /* as measured on a whole monitor: stamped with the previous vsync, and
         * arriving about 10 ms after the previous frame (measurements.md §13.4) */
        if (c.mis_stamp > 0 && !frames.empty() && u(rng) < c.mis_stamp &&
            std::llabs(frames.back().ts - (ideal - Is)) <= ms(1)) {
            ts = frames.back().ts;
            arrived = std::max(frames.back().arrived + ms(1), frames.back().arrived + ms(9 + u(rng) * 3));
        }
        frames.push_back({ts, arrived});
    }

    Pacer p;
    p.reset(I, F);
    if (c.vsync_hz > 0)
        p.set_refresh((int64_t)(F / c.vsync_hz)); /* the capture base passes DWM's refresh */
    Result r;
    size_t next = 0;
    int64_t index = 0;
    int last_kind = 0; /* +1 sent, -1 repeat */
    /* sends of a slower source should come every floor/ceil(out/src) ticks, and
     * for a half-way ratio (24 on 60: 2.5) the two alternate */
    const double ratio = c.out_fps / c.src_fps;
    const int64_t lo_gap = (int64_t)std::floor(ratio), hi_gap = (int64_t)std::ceil(ratio);
    const bool alternate = std::fabs(ratio - std::floor(ratio) - 0.5) < 1e-6;
    int64_t last_send_k = -1, last_gap = 0;
    std::vector<int64_t> set_arrived(Pacer::kSets, 0);
    int64_t shift = 0;
    const int64_t warm_end = t0 + (int64_t)(warmup * F);
    const int64_t lat_top = ms(c.lat_ms + c.lat_jit_ms + (c.spike_rate > 0 ? c.spike_ms : 0) + 1.0);
    for (int64_t k = 0;; ++k) {
        if (c.grid_shift_at >= 0 && shift == 0 && t0 + k * I > t0 + (int64_t)(c.grid_shift_at * F))
            shift = ms(7.3);
        const int64_t tick = t0 + k * I + shift;
        if (tick > end)
            break;
        const int64_t call = tick + ms(c.writer_lag_ms + u(rng) * c.call_jit_ms);
        if (c.pause_from >= 0 && tick > t0 + (int64_t)(c.pause_from * F) && tick < t0 + (int64_t)(c.pause_to * F))
            continue; /* the transfer role writes an image and does not ask */
        while (next < frames.size() && frames[next].arrived <= call) {
            const int s = p.write_set();
            p.on_frame(s, c.bad_ts ? 0 : frames[next].ts, frames[next].arrived, index++);
            ++next;
        }
        const Pacer::Stats before = p.stats();
        const int set = p.pick(tick, call);
        const Pacer::Stats after = p.stats();
        if (tick < warm_end)
            continue;
        r.ticks++;
        r.skipped += after.skipped - before.skipped;
        r.forced += after.forced - before.forced;
        r.jumps += after.jumps - before.jumps;
        r.moves += after.moves - before.moves;
        if (set >= 0) {
            r.sent++;
            const int64_t ts = c.bad_ts ? p.set(set).arrived : p.set(set).raw;
            r.max_hold = std::max(r.max_hold, tick - ts);
            /* the first ideal tick at which the frame was surely there */
            const int64_t there = ts + lat_top;
            const int64_t nat = ((there - t0 - shift) + I - 1) / I * I + t0 + shift;
            if (tick - nat > I)
                r.late_hold++;
            if (last_kind == 1)
                r.double_send++;
            last_kind = 1;
            if (ratio > 1 && last_send_k >= 0) {
                const int64_t gap = k - last_send_k;
                if (gap < lo_gap || gap > hi_gap || (alternate && gap == last_gap)) {
                    r.cadence_bad++;
                    if (std::getenv("PACER_DEBUG"))
                        std::printf("    cad k=%lld gap=%lld last=%lld D=%.2f step=%.3f\n", (long long)k, (long long)gap,
                                    (long long)last_gap, p.stats().delay * 1000.0 / F, p.stats().step * 1000.0 / F);
                }
                last_gap = gap;
            }
            last_send_k = k;
        } else {
            r.repeats++;
            if (last_kind == -1)
                r.double_repeat++;
            last_kind = -1;
        }
    }
    if (c.stop_at >= 0)
        r.last_frame_sent = p.last_sent() == index - 1;
    r.delay = p.stats().delay;
    r.smoothed = p.stats().smoothed;
    r.step = p.stats().step;
    return r;
}

static int failures = 0;

static void check(bool ok, const char *name, const char *what)
{
    if (!ok) {
        std::printf("  FAIL %s: %s\n", name, what);
        ++failures;
    }
}

static void show(const Case &c, const Result &r)
{
    std::printf("%-34s ticks %5lld sent %5lld rep %4lld skip %4lld forced %3lld jumps %2lld moves %3lld "
                "2rep %3lld 2send %4lld late %lld cad %lld ts->sent<=%.1fms D=%.1fms sm %lld step %.2fms\n",
                c.name, (long long)r.ticks, (long long)r.sent, (long long)r.repeats, (long long)r.skipped,
                (long long)r.forced, (long long)r.jumps, (long long)r.moves, (long long)r.double_repeat,
                (long long)r.double_send, (long long)r.late_hold, (long long)r.cadence_bad, r.max_hold * 1000.0 / F,
                r.delay * 1000.0 / F, (long long)r.smoothed, r.step * 1000.0 / F);
}

int main()
{
    /* 1. same rate, every phase against the tick grid: nothing repeated or skipped */
    for (int i = 0; i < 20; ++i) {
        Case c{"same 60/60"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.phase_ms = i * (1000.0 / 60) / 20;
        char name[64];
        std::snprintf(name, sizeof(name), "same 60/60 phase %.2fms", c.phase_ms);
        c.name = name;
        const Result r = run(c);
        show(c, r);
        check(r.repeats == 0 && r.skipped == 0, c.name, "repeats or skips at an equal rate");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    /* 2. same rate, rough timestamps (a source that does not follow vsync) */
    {
        Case c{"same 60/60 ts jitter 1ms"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.ts_jit_ms = 1.0;
        const Result r = run(c);
        show(c, r);
        check(r.repeats <= 2 && r.skipped <= 2, c.name, "too many repeats or skips");
    }

    /* 3. half rate: exactly every second tick repeats, never two in a row */
    {
        Case c{"half 30/60"};
        c.src_fps = 30;
        c.out_fps = 60;
        const Result r = run(c);
        show(c, r);
        check(r.skipped == 0, c.name, "skipped frames");
        check(r.double_repeat == 0 && r.double_send == 0, c.name, "uneven pattern");
    }

    /* 4. faster capture (the 1.5x ceiling): one in three skipped, nothing repeated */
    {
        Case c{"fast 90/60"};
        c.src_fps = 90;
        c.out_fps = 60;
        const Result r = run(c);
        show(c, r);
        check(r.repeats == 0, c.name, "repeats while frames come faster");
        check(r.skipped >= r.ticks / 2 - 2 && r.skipped <= r.ticks / 2 + 2, c.name, "skips are not one in three");
    }

    /* 5. 60Hz monitor against a 30fps stream: one of two skipped */
    {
        Case c{"double 60/30"};
        c.src_fps = 60;
        c.out_fps = 30;
        const Result r = run(c);
        show(c, r);
        check(r.repeats == 0, c.name, "repeats");
        check(r.skipped >= r.ticks - 2 && r.skipped <= r.ticks + 2, c.name, "skips are not one of two");
    }

    /* 6. slow drift: only the repeats the rate difference forces */
    {
        Case c{"drift 59.94/60 30s"};
        c.src_fps = 59.94;
        c.out_fps = 60;
        c.seconds = 30;
        const Result r = run(c);
        show(c, r);
        /* 60 - 59.94 = 0.06 a second -> 1.7 in 29 s */
        check(r.repeats <= 3 && r.skipped <= 1, c.name, "more than the drift forces");
    }
    {
        Case c{"drift 60.06/60 30s"};
        c.src_fps = 60.06;
        c.out_fps = 60;
        c.seconds = 30;
        const Result r = run(c);
        show(c, r);
        check(r.skipped <= 3 && r.repeats <= 1, c.name, "more than the drift forces");
    }

    /* 7. 120 on 120 with a wider latency spread */
    {
        Case c{"same 120/120 lat 2..6ms"};
        c.src_fps = 120;
        c.out_fps = 120;
        c.lat_jit_ms = 4.0;
        const Result r = run(c);
        show(c, r);
        check(r.repeats <= 1 && r.skipped <= 1, c.name, "repeats or skips at an equal rate");
    }

    /* 8. occasional latency spikes */
    {
        Case c{"same 60/60 spikes 1% +10ms"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.spike_rate = 0.01;
        c.seconds = 20;
        const Result r = run(c);
        show(c, r);
        check(r.repeats + r.skipped <= r.ticks / 50, c.name, "spikes cost more than 2%");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    /* 9. the picture stops: the last frame still goes out, within one tick */
    {
        Case c{"stop after 2s"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.seconds = 4;
        c.stop_at = 2;
        const Result r = run(c);
        show(c, r);
        check(r.last_frame_sent, c.name, "the last frame never went out");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }
    {
        Case c{"stop, slow 24/60"};
        c.src_fps = 24;
        c.out_fps = 60;
        c.seconds = 4;
        c.stop_at = 2;
        const Result r = run(c);
        show(c, r);
        check(r.last_frame_sent, c.name, "the last frame never went out");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    /* 10. unusable timestamps: falls back to arrival times, keeps going */
    {
        Case c{"bad timestamps 60/60"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.bad_ts = true;
        const Result r = run(c);
        show(c, r);
        check(r.sent + r.repeats == r.ticks, c.name, "a tick went missing");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    /* 11. the transfer role starts counting again from a new grid */
    {
        Case c{"grid shift 60/60"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.grid_shift_at = 5;
        const Result r = run(c);
        show(c, r);
        check(r.repeats + r.skipped <= 2, c.name, "did not settle after the shift");
    }

    /* 12. like real WGC: timestamps on the vsync, frames arriving 14 ms early .. 3 ms late */
    {
        const double rates[][2] = {{60, 60}, {30, 60}, {60, 30}, {120, 60}, {60, 120}};
        for (auto &rt : rates) {
            Case c{"wgc-like"};
            c.src_fps = rt[0];
            c.out_fps = rt[1];
            c.ts_jit_ms = 0.0;
            c.lat_ms = -14.0;
            c.lat_jit_ms = 17.0;
            c.call_jit_ms = 1.5;
            char name[64];
            std::snprintf(name, sizeof(name), "wgc-like %.0f/%.0f", rt[0], rt[1]);
            c.name = name;
            const Result r = run(c);
            show(c, r);
            if (rt[0] == rt[1]) {
                check(r.repeats == 0 && r.skipped == 0, c.name, "repeats or skips at an equal rate");
            } else if (rt[0] < rt[1]) {
                check(r.skipped == 0, c.name, "skipped frames");
                check(r.double_repeat == 0 && r.double_send == 0, c.name, "uneven pattern");
            } else {
                check(r.repeats == 0, c.name, "repeats while frames come faster");
            }
            check(r.late_hold == 0, c.name, "held longer than one tick");
        }
    }
    {
        Case c{"wgc-like 60/60 stop after 2s"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.ts_jit_ms = 0.0;
        c.lat_ms = -14.0;
        c.lat_jit_ms = 17.0;
        c.seconds = 4;
        c.stop_at = 2;
        const Result r = run(c);
        show(c, r);
        check(r.last_frame_sent, c.name, "the last frame never went out");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    /* 13. muted for 2 s (an image goes out, no ticks are asked for): nothing counted as skipped */
    {
        Case c{"wgc-like 60/60 paused 3..5s"};
        c.src_fps = 60;
        c.out_fps = 60;
        c.ts_jit_ms = 0.0;
        c.lat_ms = -14.0;
        c.lat_jit_ms = 17.0;
        c.pause_from = 3;
        c.pause_to = 5;
        const Result r = run(c);
        show(c, r);
        check(r.skipped == 0 && r.repeats == 0, c.name, "the pause counted as skips or repeats");
    }

    /* 14. a whole monitor: a quarter of the frames stamped with the previous vsync */
    {
        const double rates[][2] = {{60, 60}, {60, 30}};
        for (auto &rt : rates) {
            Case c{"monitor-like"};
            c.src_fps = rt[0];
            c.out_fps = rt[1];
            c.ts_jit_ms = 0.0;
            c.lat_ms = -14.0;
            c.lat_jit_ms = 4.0;
            c.call_jit_ms = 1.5;
            c.mis_stamp = 0.25;
            char name[64];
            std::snprintf(name, sizeof(name), "monitor-like %.0f/%.0f", rt[0], rt[1]);
            c.name = name;
            const Result r = run(c);
            show(c, r);
            if (rt[0] == rt[1])
                check(r.repeats == 0 && r.skipped == 0, c.name, "mis-stamped frames cost repeats or skips");
            else
                check(r.repeats == 0 && r.double_send == r.ticks - 1, c.name, "uneven at half rate");
        }
    }

    /* 15. a player drawing by its own clock: shown a vsync early or late near a
     *     vsync boundary (3,3,3,1 instead of 3,2,3,2). The stream stays even. */
    {
        const double rates[][2] = {{24, 60}, {30, 60}, {23.976, 60}, {25, 60}};
        for (auto &rt : rates) {
            Case c{"player"};
            c.src_fps = rt[0];
            c.out_fps = rt[1];
            c.vsync_hz = 60;
            c.present_jit_ms = 5.0;
            c.ts_jit_ms = 0.0;
            c.lat_ms = -14.0;
            c.lat_jit_ms = 4.0;
            c.seconds = 20;
            char name[64];
            std::snprintf(name, sizeof(name), "player %.3g/%.0f jitter 5ms", rt[0], rt[1]);
            c.name = name;
            const Result r = run(c);
            show(c, r);
            check(r.skipped == 0, c.name, "skipped frames");
            /* 23.976 and 25 are not a clean ratio: allow what the rate itself forces */
            const int64_t allow = (rt[0] == 24 || rt[0] == 30) ? 2 : r.ticks / 40;
            check(r.cadence_bad <= allow, c.name, "uneven cadence");
        }
    }
    /* 16. an uneven source (a game at about 45 fps) is used as it is */
    {
        Case c{"game ~45/60"};
        c.src_fps = 45;
        c.out_fps = 60;
        c.vsync_hz = 60;
        c.present_jit_ms = 8.0;
        c.ts_jit_ms = 0.0;
        c.lat_ms = -14.0;
        c.lat_jit_ms = 4.0;
        const Result r = run(c);
        show(c, r);
        check(r.skipped == 0, c.name, "skipped frames");
    }

    /* 17. the writer held up by the encoder calls 300 ms late all along: the
     *     pacer must not freeze on repeats (it judges by at most one step back) */
    {
        const double rates[][2] = {{24, 60}, {60, 60}};
        for (auto &rt : rates) {
            Case c{"writer late"};
            c.src_fps = rt[0];
            c.out_fps = rt[1];
            c.vsync_hz = 60;
            c.present_jit_ms = 2.0;
            c.ts_jit_ms = 0.0;
            c.lat_ms = -14.0;
            c.lat_jit_ms = 4.0;
            c.writer_lag_ms = 300;
            char name[64];
            std::snprintf(name, sizeof(name), "writer 300ms late %.0f/%.0f", rt[0], rt[1]);
            c.name = name;
            const Result r = run(c);
            show(c, r);
            /* the frames stop at the end of the run while the calls go on 300 ms longer */
            check(r.sent >= r.ticks * rt[0] / rt[1] - c.writer_lag_ms / 1000.0 * rt[0] - 3, c.name, "froze on repeats");
            check(r.skipped <= 3, c.name, "skipped frames");
        }
    }

    /* 18. 24fps film on 60: uneven by nature (3:2), but nothing skipped and never held long */
    {
        Case c{"film 24/60"};
        c.src_fps = 24;
        c.out_fps = 60;
        const Result r = run(c);
        show(c, r);
        check(r.skipped == 0, c.name, "skipped frames");
        check(r.late_hold == 0, c.name, "held longer than one tick");
    }

    if (failures) {
        std::printf("pacer: %d check(s) failed\n", failures);
        return 1;
    }
    std::printf("pacer: all checks passed\n");
    return 0;
}
