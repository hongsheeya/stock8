"""국장 방향추세: 기본 규칙(12-14까지) 대 10월 규칙(12-15부터) 앞뒤 비교. 읽기 전용.

2026-12-14 사용자 지시로 PAPER("PAPER에 10월 규칙 복원해서 비교해봐")에 이어 LIVE("실투자도 적용해")에도
10월 규칙 설정 7개를 넣었다(장 마감 뒤 저장, 12-15부터 적용). 두 계좌가 같은 규칙이 되어
LIVE·PAPER를 나란히 놓는 비교는 할 수 없으므로, 규칙이 바뀐 날을 경계로 앞뒤를 비교한다.
시드가 달라(LIVE 약 42만원/건, PAPER 수천만원) 원화 손익은 합치지 않고 거래당 수익률(왕복 비용 0.10% 차감)로 본다.

두 가지를 함께 본다.
1. 실제 체결 앞뒤: 레인별 `paper_regime_trend` 왕복 거래를 12-14까지(기본 규칙)와 12-15부터(10월 규칙)로 나눈다.
   앞뒤는 시장 국면도 달라 규칙 차이만으로 읽으면 안 된다.
2. 같은 날 재생: 보관 1분봉으로 기본 규칙(A)과 10월 규칙(B)을 같은 날 다시 돌린다.
   같은 날을 두 규칙으로 보므로 규칙 차이만 보려면 이쪽이 더 깨끗하다.
   다만 재생은 실제 진입 시각과 50% 정도만 맞았다(study.py 결과 참고).

python -X utf8 research/2026-12/ks-regime-rule-check/compare_live_paper.py [앞 구간 시작일 YYYY-MM-DD]
앞 구간 시작일 기본값은 2026-12-01(LIVE 방향추세 시작일)이다. 재생도 이 날부터 돌린다.
"""
import datetime as dt
import importlib.util
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("st", os.path.join(HERE, "study.py"))
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)
rs = st.rs

SWITCH = "2026-12-15"  # 10월 규칙이 처음 적용되는 장
START = sys.argv[1] if len(sys.argv) > 1 else "2026-12-01"


def pct_line(label, trs):
    if not trs:
        return f"{label:<26} 거래 0"
    rets = [t["net"] for t in trs]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    aw = statistics.mean(wins) if wins else 0.0
    al = statistics.mean(losses) if losses else 0.0
    pf = f"{aw / abs(al):.2f}" if al else "∞"
    return (f"{label:<26} {len(trs):>3}건 승 {len(wins):>2} ({len(wins) / len(trs):.0%}) "
            f"평균이익 {aw:+.2f}% 평균손실 {al:+.2f}% 손익비 {pf} 거래당 {statistics.mean(rets):+.3f}% 합 {sum(rets):+.2f}%p")


def main():
    print(f"앞 구간 {START}부터 {SWITCH} 전까지(기본 규칙) | 뒤 구간 {SWITCH} ~ (10월 규칙) | 실행 {dt.datetime.now():%Y-%m-%d %H:%M}")
    print("\n== 1. 실제 체결 앞뒤 (paper_regime_trend, 거래당 % 기준)")
    actual = {}
    for lane in ("live", "paper"):
        trips, _ = st.load_round_trips(lane)
        actual[lane] = [t for t in trips if t["strategy"] == "paper_regime_trend" and t["day"] >= START]
    for lane in ("live", "paper"):
        name = lane.upper()
        print(pct_line(f"{name:<5} 기본 규칙(앞)", [t for t in actual[lane] if t["day"] < SWITCH]))
        print(pct_line(f"{name:<5} 10월 규칙(뒤)", [t for t in actual[lane] if t["day"] >= SWITCH]))
    days = sorted({t["day"] for lane in actual.values() for t in lane if t["day"] >= SWITCH})
    if days:
        print("  10월 규칙 적용 뒤 날짜별:")
    for d in days:
        row = []
        for lane in ("live", "paper"):
            ts = [t for t in actual[lane] if t["day"] == d]
            row.append(", ".join(f"{t['sym']} {t['net']:+.2f}% ({t['exit_reason'][:14]})" for t in ts) or "-")
        print(f"  {d} | LIVE {row[0]} | PAPER {row[1]}")

    print("\n== 2. 같은 날 재생 (보관 1분봉, A 기본 규칙 / B 10월 규칙)")
    names = sorted(f[:-5] for f in os.listdir(st.ARCH) if f.endswith(".json"))
    data = {}
    for d in names:
        b = rs.load_day(d)
        if all(b.get(s) for s in list(st.PAIRS) + ["069500", "229200"]):
            data[d] = (b, {i: rs.IndexView(b[i]) for i in ("069500", "229200")})
    rep_days = [d for d in sorted(data) if d >= START]
    if not rep_days:
        print(f"  {START} 이후 보관 분봉이 아직 없습니다.")
        return
    reps = {"A": [], "B": []}
    for d in rep_days:
        dd = dt.date.fromisoformat(d)
        prev = (dd - dt.timedelta(days=3 if dd.weekday() == 0 else 1)).isoformat()
        pc = {}
        if prev in data:
            b = data[prev][0]
            for idx in ("069500", "229200"):
                pc[idx] = b[idx][max(b[idx])]["close"]
        for key, rule in (("A", st.RULE_A), ("B", st.RULE_B)):
            for t in st.replay_day(data[d][0], data[d][1], rule, pc):
                t["day"] = d
                reps[key].append(t)
    print(f"  재생 {len(rep_days)}일 ({rep_days[0]} ~ {rep_days[-1]})")
    for label, keep in (("전체", lambda d: True), ("앞 구간", lambda d: d < SWITCH), ("뒤 구간", lambda d: d >= SWITCH)):
        n = sum(1 for d in rep_days if keep(d))
        if not n:
            continue
        print(f"  [{label} {n}일]")
        print(pct_line("  A 기본 규칙(재생)", [t for t in reps["A"] if keep(t["day"])]))
        print(pct_line("  B 10월 규칙(재생)", [t for t in reps["B"] if keep(t["day"])]))
    for d in rep_days:
        a = sum(t["net"] for t in reps["A"] if t["day"] == d)
        b = sum(t["net"] for t in reps["B"] if t["day"] == d)
        mark = "뒤" if d >= SWITCH else "앞"
        print(f"  {d} {mark} A {a:+.2f}%p ({sum(1 for t in reps['A'] if t['day'] == d)}건) | B {b:+.2f}%p ({sum(1 for t in reps['B'] if t['day'] == d)}건)")
    print("\n주의: 뒤 구간이 20거래일이 되기 전에는 차이를 판정하지 않는다. 표본이 작으면 하루 결과가 전체를 좌우한다.")


if __name__ == "__main__":
    main()
