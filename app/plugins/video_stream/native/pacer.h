/*
 * pacer.h - which captured frame goes out on each stream tick
 * (doc_v2/standard_plugins/video_stream/behaviour_pacing.md).
 *
 * Part of the Yuina VRC tools "video_stream" plugin.
 * Licensed under the GNU General Public License v2.0 or later, like the rest
 * of the plugin.
 *
 * Pure logic: no D3D, no threads, no clock of its own. Every time is a QPC
 * value handed in by the caller, so test_pacer.cpp can drive it with made-up
 * timestamps. wgc_pipe.cpp holds one Pacer per output and calls it under its
 * gpu_mtx.
 *
 * The capture side converts every frame WGC hands over into one of kSets
 * texture sets and reports it with on_frame(). The transfer role asks, once
 * per stream tick, for the frame to send (pick()). The tick is the ideal time
 * on the transfer role's grid, not the time of the call, so how late Python
 * wakes up does not change the choice.
 *
 * The WGC timestamp is the vsync the frame is shown at: exact to the refresh,
 * but the frame reaches us anywhere from about one refresh before that time
 * to a few ms after it (measurements.md §13). So the pacer judges by the
 * timestamp, never by when a frame arrived.
 *
 * Capturing a whole monitor, some frames carry the previous frame's vsync
 * (measurements.md §13.4). WGC never composes two frames for one vsync, so a
 * timestamp less than half a refresh after the previous frame's is taken as
 * the next vsync. The refresh is what DWM reports (set_refresh()); without it,
 * the smallest gap between recent timestamps stands in (right only for a source
 * that updates on every vsync now and then).
 *
 * A video drawn by its own clock (mpv, a player) is presented a vsync early or
 * late whenever its frame time falls near a vsync, so 24 fps on 60 Hz comes in
 * as 3,3,3,1 instead of 3,2,3,2 (measurements.md §13.6) and the stream would
 * copy the stutter. When the recent timestamps fit an even step of at least
 * 1.5 refreshes within a refresh (one in eight within two), each one is moved
 * onto that even step (lock()). Anything that does not fit is used as it is.
 *
 * The rule: tick T sends the newest frame whose WGC timestamp is <= T - D.
 * D (the delay) is chosen so that
 *   - it is at least the largest latency (arrival - timestamp) seen lately,
 *     so the frame is there by T whatever its arrival jitter ("dmin"),
 *   - it is less than dmin plus one tick, and
 *   - the sample point T - D keeps clear of the timestamps' phase against the
 *     tick grid, so a capture rate equal to the stream rate does not flip
 *     between "missed it, repeat" and "two at once, skip" on jitter.
 * D moves freely inside the gap between two frame phases (nothing changes
 * which frame a tick gets); it only jumps over a phase when it has to.
 * A frame that has been surely there (timestamp + dmin) for a whole tick goes
 * out regardless, so nothing stays in the buffer when no next frame comes.
 */
#ifndef WGCP_PACER_H
#define WGCP_PACER_H

#include <stdint.h>

#include <algorithm>
#include <cmath>

namespace wgcp {

class Pacer {
public:
    static const int kSets = 4;      /* texture sets: newest ones + the one being written */
    static const int kHistory = 32;  /* frames kept for latency and phase */
    static const int kSteps = 64;    /* candidate delays tried per tick */

    struct Frame {
        int64_t ts = 0;      /* the time the pacer judges by: the WGC timestamp, or arrived when that is unusable */
        int64_t raw = 0;     /* WGC SystemRelativeTime as given, in QPC ticks */
        int64_t arrived = 0; /* QPC once the frame was converted */
        int64_t index = -1;  /* capture counter, increasing; -1 = empty */
    };

    struct Stats {
        int64_t ticks = 0;
        int64_t sent = 0;    /* ticks that got a new frame           */
        int64_t repeats = 0; /* ticks with nothing new               */
        int64_t skipped = 0; /* converted frames that never went out  */
        int64_t forced = 0;  /* sent because it had waited a whole tick */
        int64_t moves = 0;   /* D moved inside a gap (free)          */
        int64_t jumps = 0;   /* D jumped over a frame phase          */
        int64_t delay = 0;   /* D, QPC ticks (negative: the timestamps run ahead) */
        int64_t lat_min = 0, lat_max = 0; /* arrival - timestamp over the history (may be negative) */
        int64_t restamped = 0; /* timestamps moved to the next vsync */
        int64_t smoothed = 0;  /* timestamps moved onto the source's even step */
        int64_t step = 0;      /* that step (QPC ticks), 0 while not locked */
    };

    /* period: one stream tick in QPC ticks. freq: QPC ticks per second. */
    void reset(int64_t period, int64_t freq)
    {
        period_ = period > 0 ? period : 1;
        freq_ = freq > 0 ? freq : 1;
        margin_ = freq_ / 1000;                                     /* 1 ms  */
        guard_ = std::max<int64_t>(freq_ / 2000, std::min<int64_t>(period_ / 8, freq_ / 250)); /* I/8, 0.5..4 ms */
        for (auto &f : sets_)
            f = Frame();
        hist_n_ = hist_pos_ = 0;
        delay_ = 0;
        have_ = false;
        dmin_ = 0;
        last_sent_ = -1;
        last_tick_ = 0;
        forget_times();
        st_ = Stats();
    }

    /* The display refresh in QPC ticks (DwmGetCompositionTimingInfo); 0 = unknown. */
    void set_refresh(int64_t qpc) { refresh_ = qpc > 0 ? qpc : 0; }

    /* Forget the frames (the capture target changed); keep the counters. */
    void clear()
    {
        for (auto &f : sets_)
            f = Frame();
        hist_n_ = hist_pos_ = 0;
        delay_ = 0;
        have_ = false;
        forget_times();
    }

    /* The set the next frame is converted into: an empty one, else the oldest. */
    int write_set() const
    {
        int best = 0;
        for (int i = 0; i < kSets; ++i) {
            if (sets_[i].index < 0)
                return i;
            if (sets_[i].index < sets_[best].index)
                best = i;
        }
        return best;
    }

    /* A frame is in `set`. ts is the WGC timestamp, arrived is "now". */
    void on_frame(int set, int64_t ts, int64_t arrived, int64_t index)
    {
        sets_[set].raw = ts;
        /* A timestamp that is not on the QPC timeline (or goes backwards)
         * would steer everything wrong; the arrival time is a worse but
         * honest stand-in. A timestamp ahead of the arrival is normal. */
        const int64_t lat = arrived - ts;
        if (ts <= 0 || lat > freq_ / 4 || lat < -freq_ / 4 || ts < last_raw_) {
            ts = arrived;
        } else {
            if (last_raw_ > 0 && ts - last_raw_ >= margin_) {
                gaps_[gap_pos_] = ts - last_raw_;
                gap_pos_ = (gap_pos_ + 1) % kHistory;
                gap_n_ = std::min(gap_n_ + 1, kHistory);
            }
            last_raw_ = ts;
            /* one vsync, one frame: a stamp too close to the last is the next vsync */
            const int64_t v = refresh();
            if (last_eff_ > 0 && ts - last_eff_ < v / 2) {
                ts = last_eff_ + v;
                st_.restamped++;
            }
        }
        last_eff_ = ts;
        ts = lock(ts);
        sets_[set].ts = ts;
        sets_[set].arrived = arrived;
        sets_[set].index = index;
        hist_ts_[hist_pos_] = ts;
        hist_lat_[hist_pos_] = arrived - ts;
        hist_pos_ = (hist_pos_ + 1) % kHistory;
        hist_n_ = std::min(hist_n_ + 1, kHistory);
    }

    /*
     * The frame to send on the tick whose ideal time is `tick`; `now` is the time
 * of the call (a tick more than one step behind it is taken as one step).
     * Returns the set index, or -1 to repeat the last one sent.
     * Call it once per tick; ticks are expected every `period`.
     */
    int pick(int64_t tick, int64_t now)
    {
        st_.ticks++;
        /* A writer held up by the encoder (a full pipe) asks for ticks far in
         * the past. Only the last few frames are kept, all newer than such a
         * tick, so nothing would ever qualify and the stream would freeze on
         * repeats. Move such a tick forward by whole steps, which keeps its
         * phase on the grid, to within a step and a half of now; the number of
         * steps changes only when the lag does by more than half a step. */
        int64_t moved = tick + tick_shift_ * period_;
        if (now - moved > period_ + period_ / 2 || moved > now) {
            tick_shift_ = std::max<int64_t>(0, (now - tick) / period_);
            moved = tick + tick_shift_ * period_;
        }
        tick = moved;
        /* Ticks that were not asked for (an image was sent instead, or the
         * stream was not running): the frames converted meanwhile were never
         * candidates, so they do not count as skipped. */
        const bool resumed = last_tick_ != 0 && tick - last_tick_ > period_ + period_ / 2;
        last_tick_ = tick;
        const Frame *newest = nullptr;
        for (auto &f : sets_)
            if (f.index >= 0 && (!newest || f.index > newest->index))
                newest = &f;
        if (!newest || newest->index <= last_sent_) {
            st_.repeats++;
            return -1;
        }
        adapt(tick);

        /* newest frame at or before the sample point */
        const int64_t sample = tick - delay_;
        const Frame *best = nullptr;
        for (auto &f : sets_)
            if (f.index > last_sent_ && f.ts <= sample && (!best || f.index > best->index))
                best = &f;
        /* ... unless the newest one has surely been there for a whole tick */
        if (tick - newest->ts >= dmin_ + period_ && best != newest) {
            best = newest;
            st_.forced++;
        }
        if (!best) {
            st_.repeats++;
            return -1;
        }
        if (last_sent_ >= 0 && !resumed)
            st_.skipped += best->index - last_sent_ - 1;
        last_sent_ = best->index;
        st_.sent++;
        return (int)(best - sets_);
    }

    int64_t last_sent() const { return last_sent_; }
    const Frame &set(int i) const { return sets_[i]; }

    Stats stats() const
    {
        Stats s = st_;
        s.delay = delay_;
        int64_t lo = 0, hi = 0;
        latency(&lo, &hi);
        s.lat_min = lo;
        s.lat_max = hi;
        s.step = step_;
        return s;
    }

private:
    void forget_times()
    {
        last_raw_ = last_eff_ = 0;
        gap_n_ = gap_pos_ = 0;
        lock_n_ = lock_pos_ = 0;
        step_ = 0;
        last_lock_ = 0;
    }

    /*
     * Moves a timestamp onto the even step of a regular source (see the top of
     * the file). Fits t = a + step * k over the recent timestamps, k being the
     * step count from the oldest (a dropped frame just skips a k).
     */
    int64_t lock(int64_t ts)
    {
        lock_ts_[lock_pos_] = ts;
        lock_pos_ = (lock_pos_ + 1) % kLock;
        lock_n_ = std::min(lock_n_ + 1, kLock);
        step_ = 0;
        if (lock_n_ < kLockMin)
            return ts;
        const int first = (lock_pos_ - lock_n_ + kLock) % kLock;
        const int64_t t0 = lock_ts_[first];
        double t[kLock];
        for (int i = 0; i < lock_n_; ++i)
            t[i] = (double)(lock_ts_[(first + i) % kLock] - t0);
        const double v = (double)refresh();
        /* a first guess at the step: the median span over m frames, divided by m
         * (single gaps of a 3:2 cadence are 2 or 3 refreshes, never the 2.5 step) */
        const int m = std::min(8, lock_n_ - 1);
        double spans[kLock];
        int ns = 0;
        for (int i = 0; i + m < lock_n_; ++i)
            spans[ns++] = (t[i + m] - t[i]) / m;
        std::nth_element(spans, spans + ns / 2, spans + ns);
        const double p0 = spans[ns / 2];
        if (p0 < 1.5 * v) {
            last_lock_ = 0;
            return ts; /* as fast as the display: already on the vsyncs */
        }
        /* Step counts gap by gap, so a dropped frame just skips a count. A gap
         * is a step give or take a refresh; at exactly 2 refreshes a step (30 fps
         * on 60 Hz) the gaps come as 1 and 3 refreshes, half and one and a half
         * steps, so the count rounds a little low rather than at the half. */
        double k[kLock];
        k[0] = 0;
        for (int i = 1; i < lock_n_; ++i)
            k[i] = k[i - 1] + std::max(1.0, std::floor((t[i] - t[i - 1]) / p0 + 0.25));
        double sk = 0, st = 0, skk = 0, skt = 0;
        for (int i = 0; i < lock_n_; ++i) {
            sk += k[i];
            st += t[i];
            skk += k[i] * k[i];
            skt += k[i] * t[i];
        }
        const double n = (double)lock_n_;
        const double den = n * skk - sk * sk;
        if (den <= 0)
            return ts;
        const double step = (n * skt - sk * st) / den;
        const double a = (st - step * sk) / n;
        if (step < 1.5 * v)
            return ts;
        /* Shown at the vsync after a frame time that wobbles by a few ms: up to
         * half a refresh plus the wobble either way, so a refresh is the limit.
         * A player now and then shows one frame a vsync later still; one in
         * eight may go up to two refreshes off, as long as the rest fit. */
        int off = 0;
        for (int i = 0; i < lock_n_; ++i) {
            const double r = std::fabs(t[i] - (a + step * k[i]));
            if (r > 2 * v || (r > v && ++off > lock_n_ / 8)) {
                last_lock_ = 0;
                return ts; /* does not fit an even step */
            }
        }
        /* The fitted line moves a little with every frame, most at its newest
         * end and in its slope. Once locked, go on from the last locked time by
         * whole steps of a step that follows the fit only slowly, and lean just
         * a little towards the line each time, so the locked times themselves
         * do not wobble across a tick boundary. */
        const double fit = (double)t0 + a + step * k[lock_n_ - 1];
        double want = fit;
        if (last_lock_ > 0) {
            lock_step_ += 0.02 * (step - lock_step_);
            const double d = std::max(1.0, std::floor(((double)ts - (double)last_lock_) / lock_step_ + 0.25));
            const double even = (double)last_lock_ + d * lock_step_;
            want = even + 0.05 * (fit - even);
        } else {
            lock_step_ = step;
        }
        const int64_t out = (int64_t)std::llround(want);
        if (out <= last_lock_)
            return ts;
        last_lock_ = out;
        step_ = (int64_t)std::llround(lock_step_);
        st_.smoothed += (out != ts) ? 1 : 0;
        return out;
    }

    /* the display refresh: as told, else the smallest gap between recent timestamps */
    int64_t refresh() const
    {
        if (refresh_ > 0)
            return refresh_;
        int64_t v = 0;
        for (int i = 0; i < gap_n_; ++i)
            if (v == 0 || gaps_[i] < v)
                v = gaps_[i];
        return v > 0 ? v : period_;
    }

    /* circular distance between two phases in [0, period) */
    int64_t circ(int64_t a, int64_t b) const
    {
        int64_t d = a > b ? a - b : b - a;
        return std::min(d, period_ - d);
    }

    int64_t phase(int64_t t, int64_t tick) const
    {
        int64_t p = (t - tick) % period_;
        return p < 0 ? p + period_ : p;
    }

    void latency(int64_t *lo, int64_t *hi) const
    {
        *lo = *hi = 0;
        for (int i = 0; i < hist_n_; ++i) {
            if (i == 0 || hist_lat_[i] < *lo)
                *lo = hist_lat_[i];
            if (i == 0 || hist_lat_[i] > *hi)
                *hi = hist_lat_[i];
        }
    }

    /* how far the sample point for delay d stays from every recent frame phase */
    int64_t clearance(int64_t d, int64_t tick) const
    {
        const int64_t s = phase(tick - d, tick);
        int64_t c = period_;
        for (int i = 0; i < hist_n_; ++i)
            c = std::min(c, circ(s, phase(hist_ts_[i], tick)));
        return c;
    }

    /* Would moving the sample point from delay a to delay b sweep over a frame
     * phase? If not, no tick gets a different frame: the move is free. */
    bool crosses(int64_t a, int64_t b, int64_t tick) const
    {
        const int64_t d = b > a ? b - a : a - b;
        if (d >= period_)
            return true;
        /* a larger delay moves the sample point earlier */
        const int64_t from = phase(tick - (b > a ? b : a), tick); /* the earlier end */
        for (int i = 0; i < hist_n_; ++i) {
            int64_t off = phase(hist_ts_[i], tick) - from;
            if (off < 0)
                off += period_;
            if (off > 0 && off < d)
                return true;
        }
        return false;
    }

    void adapt(int64_t tick)
    {
        int64_t lo = 0, hi = 0;
        latency(&lo, &hi);
        const int64_t dmin = hi + margin_; /* the frame is there by the tick */
        const int64_t dmax = dmin + period_ - 1;
        dmin_ = dmin;
        if (hist_n_ < 2) {
            delay_ = have_ ? std::max(delay_, dmin) : dmin;
            have_ = true;
            return;
        }
        const bool have = have_;
        const bool valid = have && delay_ >= dmin && delay_ <= dmax && clearance(delay_, tick) * 2 >= guard_;

        /* candidates across [dmin, dmax] */
        int64_t best_free = -1, best_adm = -1, best_clear = -1, best_clear_c = -1;
        const int64_t span = dmax - dmin;
        for (int i = 0; i <= kSteps; ++i) {
            const int64_t d = dmin + (span * i) / kSteps;
            const int64_t c = clearance(d, tick);
            if (c > best_clear_c) {
                best_clear_c = c;
                best_clear = d;
            }
            if (c < guard_)
                continue;
            if (best_adm < 0)
                best_adm = d; /* smallest admissible */
            if (have && best_free < 0 && !crosses(delay_, d, tick))
                best_free = d; /* smallest admissible reachable for free */
            if (span == 0)
                break;
        }

        if (best_free >= 0) {
            if (best_free != delay_)
                st_.moves++;
            delay_ = best_free;
        } else if (valid) {
            /* keep it */
        } else {
            const int64_t d = best_adm >= 0 ? best_adm : best_clear;
            if (have && d != delay_) {
                if (crosses(delay_, d, tick))
                    st_.jumps++;
                else
                    st_.moves++;
            }
            delay_ = d;
        }
        have_ = true;
    }

    Frame sets_[kSets];
    int64_t hist_ts_[kHistory] = {};
    int64_t hist_lat_[kHistory] = {};
    int hist_n_ = 0, hist_pos_ = 0;
    int64_t period_ = 1, freq_ = 1, margin_ = 0, guard_ = 0;
    int64_t delay_ = -1;
    int64_t dmin_ = 0;
    bool have_ = false;
    int64_t last_sent_ = -1;
    int64_t last_raw_ = 0, last_eff_ = 0; /* the last WGC timestamp as given / as used */
    int64_t gaps_[kHistory] = {};
    int gap_n_ = 0, gap_pos_ = 0;
    static const int kLock = 96;    /* timestamps the even step is fitted over (4 s at 24 fps) */
    static const int kLockMin = 12;
    int64_t lock_ts_[kLock] = {};
    int lock_n_ = 0, lock_pos_ = 0;
    int64_t step_ = 0, last_lock_ = 0;
    double lock_step_ = 0;
    int64_t refresh_ = 0;
    int64_t last_tick_ = 0;
    int64_t tick_shift_ = 0; /* whole steps a lagging writer's ticks are moved forward */
    Stats st_;
};

} /* namespace wgcp */

#endif /* WGCP_PACER_H */
