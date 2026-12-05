"""Streamlit dashboard: run `streamlit run app.py`."""
import json

import pandas as pd
import streamlit as st

from screener import config, db, evaluate, pipeline, report

st.set_page_config(page_title="Solana Token Screener", layout="wide")
st.title("Solana Token Screener")
st.caption("AI agent + rule engine for rug-pull and manipulation risk. Not financial advice: "
           "'no major red flags' never means safe.")

if "demo" in config.DB_PATH.name:
    st.warning("DEMO DATA: simulated tokens and outcomes, offline stand-in instead of Claude. Not real results.")
conn = db.connect()
COLORS = {"avoid": "🔴", "caution": "🟠", "no_major_red_flags": "🟢"}

tab_screen, tab_history, tab_eval = st.tabs(["Screen a token", "History", "Evaluation"])

with tab_screen:
    mint = st.text_input("Token mint address")
    use_agent = st.toggle("Use AI agent (costs a fraction of a cent per token)", value=True)
    if st.button("Screen", type="primary", disabled=not mint):
        with st.spinner("Collecting on-chain and market data..."):
            res = pipeline.screen(mint.strip(), use_agent=use_agent)
            db.save_screening(conn, res)
        m = res["snapshot"]["views"].get("market", {})
        st.subheader(f"{COLORS[res['final_verdict']]} {res['final_verdict'].replace('_', ' ').upper()}  ·  {m.get('symbol') or ''}")
        if res.get("override_note"):
            st.warning(res["override_note"])
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Liquidity", f"${(m.get('liquidity_usd') or 0):,.0f}")
        c2.metric("Market cap", f"${(m.get('market_cap_usd') or 0):,.0f}")
        c3.metric("Rules score", f"{res['rules']['risk_score']}/100")
        if res.get("agent"):
            c4.metric("Agent score", f"{res['agent']['verdict']['risk_score']}/100")
        left, right = st.columns(2)
        with left:
            st.markdown("**Agent assessment**")
            if res.get("agent"):
                v = res["agent"]["verdict"]
                st.write(v["summary"])
                for r in v["key_reasons"]:
                    st.markdown(f"- {r}")
                if v["data_gaps"]:
                    st.caption("Data gaps: " + "; ".join(v["data_gaps"]))
                st.caption(f"Confidence {v['confidence']} · {res['agent']['tool_calls']} tool calls · "
                           f"tools: {', '.join(t['tool'] for t in res['agent']['trace'])} · ${res['cost_usd']:.4f}")
            elif res.get("agent_error"):
                st.error(res["agent_error"])
            else:
                st.caption("Agent off.")
        with right:
            st.markdown("**Rule flags**")
            if not res["rules"]["flags"]:
                st.write("No rule fired.")
            for f in res["rules"]["flags"]:
                st.markdown(f"- `{f['severity']}` {f['detail']}")
        with st.expander("Raw data"):
            st.json(res["snapshot"]["views"])

with tab_history:
    rows = conn.execute("SELECT * FROM screenings ORDER BY screened_at DESC").fetchall()
    st.write(f"{len(rows)} screenings")
    if rows:
        verdict_filter = st.multiselect("Final verdict", ["avoid", "caution", "no_major_red_flags"],
                                        default=["avoid", "caution", "no_major_red_flags"])
        shown = [r for r in rows if r["final_verdict"] in verdict_filter]
        df = pd.DataFrame([report.summary_row(r) for r in shown])
        if not df.empty:
            df["dexscreener"] = "https://dexscreener.com/solana/" + df["mint"]
            st.dataframe(df, use_container_width=True, hide_index=True,
                         column_config={"dexscreener": st.column_config.LinkColumn("chart", display_text="open")})
        st.markdown("**Token detail**")
        options = {f"#{r['id']}  {r['symbol'] or '?'}  ({r['final_verdict']})": r for r in shown}
        if options:
            pick = st.selectbox("Pick a screening", list(options))
            row = options[pick]
            for name, url in report.links(row["mint"]).items():
                st.markdown(f"[{name}]({url})", unsafe_allow_html=False)
            st.code(report.format_detail(row), language=None)

with tab_eval:
    horizon = st.selectbox("Outcome horizon (hours)", [6.0, 24.0, 72.0])
    rows = db.labelled(conn, horizon)
    if not rows:
        st.info("No labelled screenings at this horizon yet. Run `python cli.py label --horizon "
                f"{horizon:g}` once screenings are old enough.")
    else:
        res = evaluate.compare(rows)
        table = []
        for name in ("rules", "rules_v2", "agent_raw", "final", "rules_any_flag", "final_any_flag", "naive_flag_all"):
            m = res.get(name)
            if m:
                table.append({"model": name, **{k: m[k] for k in ("n", "precision", "recall", "flag_rate", "accuracy", "tp", "fp", "fn", "tn")}})
        st.metric("Base rate rugged", f"{100 * res['base_rate_rugged']:.0f}%")
        st.dataframe(pd.DataFrame(table), hide_index=True, use_container_width=True)
        st.markdown("**By final verdict**")
        st.dataframe(pd.DataFrame(res["by_final_verdict"]).T, use_container_width=True)
        if len(rows) < 100:
            st.caption(f"n={len(rows)}: preliminary result, not statistically solid.")
