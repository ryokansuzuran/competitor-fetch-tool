import streamlit as st
import requests
import pandas as pd
import os
import calendar
import math
import jpholiday
from datetime import timedelta, date

st.title("🏨 競合データ取得ツール（鈴蘭天下茶屋）")
st.caption("分析・レポート生成はClaude Artifact側で行います。このツールは競合価格データの取得・CSV出力に特化しています。")

# ── APIキーの設定（Streamlitの金庫から呼び出す） ────────────────
try:
    SERP_API_KEY = st.secrets["SERP_API_KEY"]
except KeyError:
    st.error("⚠️ SerpApiキーが設定されていません。StreamlitのSecretsを確認してください。")
    st.stop()

col1, col2, col3 = st.columns(3)
with col1:
    search_area = st.text_input("検索エリア・キーワード", value="大阪本町 ホテル")
with col2:
    start_date = st.date_input("分析開始日", value=date.today(), min_value=date.today())
with col3:
    # デフォルトの終了日は「開始日が含まれる月の末日」
    days_in_start_month = calendar.monthrange(start_date.year, start_date.month)[1]
    default_end = date(start_date.year, start_date.month, days_in_start_month)
    if default_end < start_date:
        default_end = start_date
    end_date = st.date_input("分析終了日", value=default_end, min_value=start_date)

st.caption("開始日は「今日以降」のみ選択できます。Google Hotelsは過去日の空室検索に対応していないためです。")

st.markdown("##### 📍 自社ホテルの位置（競合との距離判定に使用）")
col_lat, col_lon, col_tier1, col_tier2 = st.columns(4)
with col_lat:
    own_lat = st.number_input("緯度", value=34.642325149435656, format="%.8f")
with col_lon:
    own_lon = st.number_input("経度", value=135.4975678362115, format="%.8f")
with col_tier1:
    walk_zone_km = st.number_input("徒歩圏内とみなす距離(km)", value=1.0, min_value=0.1, step=0.1)
with col_tier2:
    nearby_zone_km = st.number_input("近隣エリアとみなす距離(km)", value=3.0, min_value=0.1, step=0.1)


def haversine_distance_km(lat1, lon1, lat2, lon2):
    """2点間の距離をkm単位で計算する（ハーバサイン公式）"""
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def get_area_tier(distance_km):
    """自社ホテルからの距離に応じてエリア区分を判定する"""
    if distance_km is None:
        return "不明"
    if distance_km <= walk_zone_km:
        return f"徒歩圏内（{walk_zone_km}km以内）"
    elif distance_km <= nearby_zone_km:
        return f"近隣エリア（{walk_zone_km}〜{nearby_zone_km}km）"
    else:
        return f"エリア外（{nearby_zone_km}km超）"


n_days = (end_date - start_date).days + 1
month_dates = [start_date + timedelta(days=i) for i in range(n_days)]


def get_price_tier(d):
    """日付から定価の適用区分（日～木／金・土・祝前日）を判定する"""
    is_weekend_or_eve = d.weekday() in (4, 5) or jpholiday.is_holiday(d + timedelta(days=1))
    return "金・土・祝前日" if is_weekend_or_eve else "日～木"


tier_counts = pd.Series([get_price_tier(d) for d in month_dates]).value_counts()
tier_summary_str = (
    f"日～木: {tier_counts.get('日～木', 0)}日 / "
    f"金・土・祝前日: {tier_counts.get('金・土・祝前日', 0)}日"
)
st.caption(f"対象期間（{start_date.strftime('%Y-%m-%d')}〜{end_date.strftime('%Y-%m-%d')}・{n_days}日間）の内訳：{tier_summary_str}")

include_vacation_rentals = st.checkbox("🏠 民泊（バケーションレンタル）も含めて調査する", value=True)

fetch_mode = st.radio(
    "競合データの取得方式",
    ["代表日サンプリング（コスト重視）", "全日程取得（精度重視）"],
    help="サンプリングは月内から平日・週末をバランスよく6〜8日程度選び、価格傾向を推測します。"
         "全日程取得は月内すべての日を取得するため精度は高い一方、SerpApiのリクエスト数が大きく増えます。"
)


def get_sample_dates(dates_in_month):
    """月内から代表的な平日・週末を、月初・月中・月末それぞれからピックアップする"""
    n = len(dates_in_month)
    thirds = [dates_in_month[:n // 3], dates_in_month[n // 3:2 * n // 3], dates_in_month[2 * n // 3:]]
    picks = []
    for chunk in thirds:
        wd = next((d for d in chunk if d.weekday() < 5), None)
        we = next((d for d in chunk if d.weekday() >= 5), None)
        if wd:
            picks.append(wd)
        if we:
            picks.append(we)
    return sorted(set(picks))


if fetch_mode.startswith("代表日"):
    fetch_dates = get_sample_dates(month_dates)
else:
    fetch_dates = month_dates

n_calls = len(fetch_dates) * (2 if include_vacation_rentals else 1)
st.info(
    f"📊 この設定でのSerpApiリクエスト数：最大 **{n_calls}回**"
    f"（対象日 {len(fetch_dates)}日 × {'ホテル＋民泊' if include_vacation_rentals else 'ホテルのみ'}）"
)

if "hotel_df" not in st.session_state:
    st.session_state.hotel_df = None

if st.button("🔍 競合データを取得"):

    def fetch_properties(params):
        """SerpApiのGoogle Hotelsエンジンを呼び出し、properties配列を返す"""
        resp = requests.get("https://serpapi.com/search.json", params=params)
        resp.raise_for_status()
        return resp.json().get("properties", [])

    def format_rating(value):
        """評価値を小数第1位に丸める。値が無い場合は「―」を返す"""
        return round(value, 1) if isinstance(value, (int, float)) else "―"

    def extract_property_info(h, prop_type, target_day):
        """ホテル/民泊のプロパティ情報から、比較分析に使う項目を抽出する"""
        rate_info = h.get("rate_per_night", {})
        gps = h.get("gps_coordinates", {})
        comp_lat, comp_lon = gps.get("latitude"), gps.get("longitude")
        if comp_lat is not None and comp_lon is not None:
            distance_km = round(haversine_distance_km(own_lat, own_lon, comp_lat, comp_lon), 2)
        else:
            distance_km = None

        info = {
            "日付": target_day.strftime("%Y-%m-%d"),
            "種別": prop_type,
            "施設名": h.get("name", "名称不明"),
            "距離(km)": distance_km,
            "エリア区分": get_area_tier(distance_km),
            "最安値(1泊)": rate_info.get("lowest", "価格なし(満室の可能性)"),
            "最安値_数値": rate_info.get("extracted_lowest"),  # 集計用の数値（満室時はNone）
            "評価スコア": format_rating(h.get("overall_rating")),
            "レビュー数": h.get("reviews", "―"),
            "立地評価": format_rating(h.get("location_rating")),
        }
        if prop_type == "ホテル":
            info["特徴"] = h.get("hotel_class", "―")
        else:
            essential = h.get("essential_info", [])
            info["特徴"] = "、".join(essential) if essential else "―"
        return info

    with st.spinner(f"競合ホテル・民泊データを取得中...（最大{n_calls}回のリクエスト）"):
        try:
            hotel_list = []
            progress = st.progress(0.0)

            for i, d in enumerate(fetch_dates):
                check_in_str = d.strftime("%Y-%m-%d")
                check_out_str = (d + timedelta(days=1)).strftime("%Y-%m-%d")

                base_params = {
                    "engine": "google_hotels",
                    "q": search_area,
                    "check_in_date": check_in_str,
                    "check_out_date": check_out_str,
                    "adults": "1",
                    "currency": "JPY",
                    "gl": "jp",
                    "hl": "ja",
                    "api_key": SERP_API_KEY
                }

                for h in fetch_properties(base_params):
                    hotel_list.append(extract_property_info(h, "ホテル", d))

                if include_vacation_rentals:
                    vr_params = {**base_params, "vacation_rentals": "true"}
                    for h in fetch_properties(vr_params):
                        hotel_list.append(extract_property_info(h, "民泊", d))

                progress.progress((i + 1) / len(fetch_dates))

            if hotel_list:
                df = pd.DataFrame(hotel_list)
                st.session_state.hotel_df = df
                n_hotel = sum(1 for r in hotel_list if r["種別"] == "ホテル")
                n_vr = sum(1 for r in hotel_list if r["種別"] == "民泊")
                st.success(
                    f"✅ {len(df)}件のデータを取得しました！"
                    f"（ホテル {n_hotel}件・民泊 {n_vr}件／{len(fetch_dates)}日分）"
                )
            else:
                st.error("該当するデータが見つかりませんでした。")
        except requests.exceptions.RequestException as e:
            st.error(f"⚠️ SerpApiへの通信でエラーが発生しました: {e}")
        except Exception as e:
            st.error(f"⚠️ データ取得処理でエラーが発生しました: {e}")

if st.session_state.hotel_df is not None:
    st.dataframe(st.session_state.hotel_df, use_container_width=True)
    st.caption("表の右上にあるダウンロードアイコンから、CSVとして書き出せます。書き出したファイルをArtifact側に読み込ませてください。")
