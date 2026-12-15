"""Unplanned check (written after reading results.txt; not part of PREREG, does
not change any verdict): is the grid's "trading effect" (grid minus the same
average holding, PREREG criterion 6) evidence of real mean reversion, or does
it come from the comparison itself?

For each D(+-20%, 20 steps) 30-day window, the window's 5m bars are reshuffled
in time (each bar keeps its open/high/low/close relative to the previous close
and its traded/empty flag), 20 times per window, seed 20261202:
  - shuffled      : same start and end price, same bar moves, no time order
  - shuffled flat : the same, with the window's average close-to-close drift removed
If the effect is as large on shuffled paths, it is a property of the
comparison (the grid holds more after falls), not of the price data.
A shuffled-flat path ends exactly at its start price, the best case for a grid.

Second comparison: a constant exposure equal to the grid's average holding over
all windows of the period (phi), i.e. phi x the 100% buy-and-hold return of
each window, instead of each window's own average (which is known only after
the window and is large exactly in the windows that fell).

  python -X utf8 extra_check.py > extra_check.txt
"""
import importlib.util
import os

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("frequent_study", os.path.join(HERE, "study.py"))
st = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(st)

K = 20
R, N, DAYS = 0.20, 20, 30


def shuffled(bars, i0, i1, rng, flat):
    prev = bars.C[i0 - 1:i1 - 1]
    ro, rh, rl, rc = (x[i0:i1] / prev for x in (bars.O, bars.H, bars.L, bars.C))
    real = bars.real[i0:i1]
    p = rng.permutation(i1 - i0)
    ro, rh, rl, rc, real = ro[p], rh[p], rl[p], rc[p], real[p]
    if flat:
        rc = rc * np.exp(-np.log(rc).mean())
    c = bars.C[i0 - 1] * np.cumprod(rc)
    cp = np.concatenate([[bars.C[i0 - 1]], c[:-1]])
    o, h, l = cp * ro, cp * rh, cp * rl
    h = np.maximum.reduce([h, o, c])
    l = np.minimum.reduce([l, o, c])
    return st.Bars.synthetic(o, h, l, c, real=real, tick=bars.tick[i0])


def run(coins, a, b, f_lim, c_mkt, half_tick, rng, label):
    real_rg, real_eff, sh_rg, sh_eff, fl_rg, fl_eff, diff = [], [], [], [], [], [], []
    rbh, qf, starts = [], [], []
    for s in st.mondays(a, b, DAYS):
        per_diff = []
        for bars in coins:
            i0 = bars.idx(s)
            i1 = i0 + DAYS * st.SLOTS
            g = st.grid_window(bars, i0, i1, R, N, f_lim, c_mkt, half_tick)
            real_rg.append(g["r_g"])
            real_eff.append(g["effect"])
            rbh.append(g["r_bh"])
            qf.append(g["qbar_frac"])
            e_sh = []
            for _k in range(K):
                gs = st.grid_window(shuffled(bars, i0, i1, rng, False), 0, i1 - i0, R, N, f_lim, c_mkt, half_tick)
                gf = st.grid_window(shuffled(bars, i0, i1, rng, True), 0, i1 - i0, R, N, f_lim, c_mkt, half_tick)
                sh_rg.append(gs["r_g"]); sh_eff.append(gs["effect"]); e_sh.append(gs["effect"])
                fl_rg.append(gf["r_g"]); fl_eff.append(gf["effect"])
            per_diff.append(g["effect"] - np.mean(e_sh))
        diff.append(np.mean(per_diff))
    mu, t, _p = st.newey_west_t(diff, 5)
    pc = st.pct
    phi = float(np.mean(qf))
    n_c = len(coins)
    gap = np.array(real_rg) - phi * np.array(rbh)
    gap_by_start = gap.reshape(-1, n_c).mean(axis=1)
    mu2, t2, _p2 = st.newey_west_t(gap_by_start, 5)
    print(f"{label}")
    print(f"  실제 경로      : 그리드 평균 {pc(np.mean(real_rg))}, 매매 효과 평균 {pc(np.mean(real_eff))}")
    print(f"  섞은 경로      : 그리드 평균 {pc(np.mean(sh_rg))}, 매매 효과 평균 {pc(np.mean(sh_eff))}")
    print(f"  섞고 추세 제거 : 그리드 평균 {pc(np.mean(fl_rg))}, 매매 효과 평균 {pc(np.mean(fl_eff))}")
    print(f"  실제 - 섞은 경로 매매 효과 (시작일별 3코인 평균): {pc(mu)}, NW t {t:+.2f}")
    print(f"  고정 비중 비교: 기간 평균 보유 비중 {phi * 100:.1f}% x 100% 보유 수익 = 평균 {pc(phi * np.mean(rbh))}; "
          f"그리드 - 고정 비중 = {pc(mu2)}, NW t {t2:+.2f}")


def main():
    coins = [st.Bars(m) for m in st.COINS3]
    rng = np.random.default_rng(20261202)
    print(f"D(±{int(R * 100)}%, {N}단) {DAYS}일 창, 창마다 {K}번 섞음\n")
    for period, (a, b) in (("주 구간", st.MAIN), ("시험 구간", st.TEST)):
        run(coins, a, b, 0.0, 0.0, False, rng, f"{period}, 비용 0")
        run(coins, a, b, st.UPBIT, st.FEE, True, rng, f"{period}, 업비트 (지정가 0.05%, 시장가 0.10% + 반 호가)")
        print()


if __name__ == "__main__":
    main()
