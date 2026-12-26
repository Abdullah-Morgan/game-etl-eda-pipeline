import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from typing import Optional

import pandas as pd
import requests
from pydantic import BaseModel, Field, ValidationError

URL = "https://api.rawg.io/api/games"


class GameModel(BaseModel):
    name: str = Field(min_length=1)
    released: Optional[str] = None
    rating: float = Field(ge=0.0, le=5.0)
    ratings_count: int = Field(ge=0)


def fetch_year(year, api_key):
    params = {
        "key": api_key,
        "dates": f"{year}-01-01,{year}-12-31",
        "ordering": "-added",
        "page_size": 40,
    }
    try:
        res = requests.get(URL, params=params, timeout=10)
        if res.status_code == 200:
            return res.json().get("results", [])
    except requests.RequestException:
        pass
    return []


def run_live_pipeline(api_key, start_year=2010, end_year=2026):
    # 1. EXTRACT (in parallel so all 17 years finish in ~2 seconds)
    raw_games = []
    years = list(range(start_year, end_year + 1))
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = executor.map(lambda y: fetch_year(y, api_key), years)
        for batch in results:
            raw_games.extend(batch)

    # 2. TRANSFORM (Pydantic validation + Pandas cleaning)
    valid_games = []
    for item in raw_games:
        try:
            game = GameModel(**item)
            if game.released and game.rating > 0:
                valid_games.append(game.model_dump())
        except ValidationError:
            continue

    df = pd.DataFrame(valid_games)
    df["released"] = pd.to_datetime(df["released"], errors="coerce")
    df = df.dropna(subset=["released"])
    df["release_year"] = df["released"].dt.year.astype(int)
    df["released"] = df["released"].dt.strftime("%Y-%m-%d")

    df = df[(df["release_year"] >= start_year) & (df["release_year"] <= end_year)]
    df = df.drop_duplicates(subset=["name"])
    df = df.sort_values(
        by=["release_year", "rating", "ratings_count"],
        ascending=[True, False, False],
    )
    top5_df = df.groupby("release_year", as_index=False).head(5)
    top5_df = top5_df[["release_year", "name", "released", "rating", "ratings_count"]]

    # 3. EDA
    yearly = top5_df.groupby("release_year").agg(
        avg_rating=("rating", "mean"),
        total_ratings_count=("ratings_count", "sum"),
        game_count=("name", "count"),
    ).reset_index()
    yearly["avg_rating"] = yearly["avg_rating"].round(2)

    top_per_year = top5_df.sort_values(
        by=["release_year", "rating", "ratings_count"],
        ascending=[True, False, False],
    ).groupby("release_year").first().reset_index()

    yearly = yearly.merge(
        top_per_year[["release_year", "name", "rating"]].rename(
            columns={"name": "top_game_name", "rating": "top_game_rating"}
        ),
        on="release_year",
    )

    best_year_row = yearly.sort_values(by="avg_rating", ascending=False).iloc[0]
    best_game_row = top5_df.sort_values(
        by=["rating", "ratings_count"], ascending=[False, False]
    ).iloc[0]

    return {
        "source": "RAWG Live API",
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "summary": {
            "best_year": int(best_year_row["release_year"]),
            "best_year_avg": float(best_year_row["avg_rating"]),
            "top_game_name": str(best_game_row["name"]),
            "top_game_rating": float(best_game_row["rating"]),
            "top_game_year": int(best_game_row["release_year"]),
            "total_games": int(len(top5_df)),
            "overall_avg_rating": round(float(top5_df["rating"].mean()), 2),
        },
        "yearly": yearly.to_dict(orient="records"),
        "games": top5_df.to_dict(orient="records"),
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        api_key = os.environ.get("RAWG_API_KEY")
        if not api_key:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "RAWG_API_KEY is not set on Vercel"}).encode())
            return

        try:
            payload = run_live_pipeline(api_key)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode())
