import re
import unicodedata
import joblib
import numpy as np
import pandas as pd
import streamlit as st
from api import anilist
from dashboard.data import _parse_staff, _split
from src.pipeline import helpers

# trained in the predict_anime_score repo; unpickling it needs anime_transformers.py at the root of this repo
MODEL_PATH = "model/pipe.joblib"
# error of the model on the 2026 works it never saw, in score points
TEST_RMSE = 6.69
# the relation columns of build_row, in the order the model saw them
RELATIONS = [r.lower() for r in anilist.RELATIONS]
# columns, in order, of the clean csv the model was trained with (predict_anime_score/notebooks/clean.ipynb)
FEATURES = [
    "type", "episodes", "episode_duration_min", "source", "release_season", "release_year", "main_studios", "genres",
    "tags", "country_of_origin", *[f"is_{r}" for r in RELATIONS], "main_staff", "streaming_sites", "is_adult",
    "has_english_title", "n_streaming_sites", "n_studios_involved",
]
LIST_FEATURES = ["main_studios", "genres", "tags", "main_staff", "streaming_sites"]
# the training data merged the streaming sites that appear under more than one name
SITE_ALIAS = {"primevideo": "amazonprimevideo", "wetv": "tencentvideo", "iq": "iqiyi", "youkutv": "youku",
              "bilibilitv": "bilibili", "star": "disneyplus"}
# the countries the model saw, the rest get no country at all
COUNTRIES = ["JP", "CN"]
# music videos are left out, the model never saw one
TYPES = ["TV", "TV_SHORT", "MOVIE", "OVA", "ONA", "SPECIAL"]
# the sources AniList reports by default and the model saw; a missing one is UNKNOWN, as in training
SOURCES = ["MANGA", "ORIGINAL", "LIGHT_NOVEL", "VISUAL_NOVEL", "VIDEO_GAME", "OTHER", "UNKNOWN"]
# episodes and duration can be missing, the model fills them with the median of the format
REQUIRED = ["type", "source", "season", "season_year", "country_of_origin", "has_english_title", "is_adult"]
# AniList lists staff by relevance, the fetch keeps the first ten as it did for the training data
N_STAFF = 10
LIST_FIELDS = ["genres", "tags", "studios", "main_studios", "main_staff", "streaming_sites"]
# relations is a list of RELATIONS keys, the relations the work has
BLANK = {field: None for field in REQUIRED + ["episodes", "duration"]} | {field: [] for field in LIST_FIELDS + ["relations"]}


def clean_string(name):
    """'Slice of Life' -> 'sliceoflife', the same normalization the training data got"""
    name = unicodedata.normalize("NFKC", name).lower()
    return re.sub(r"[\W_]+", "", name)


def clean_names(names):
    """normalized, deduplicated and sorted names, the ones left empty are dropped"""
    return sorted({clean_string(n) for n in names} - {""})


def invalid_names(names):
    """names the normalization would leave empty, they have no letter or digit"""
    return [n for n in names if not clean_string(n)]


@st.cache_data(ttl=3600, show_spinner="Searching AniList...")
def fetch(title, work_type):
    """up to 10 AniList matches cleaned like the pipeline cleans fetched works, empty when nothing matched.
    Raises when AniList can't be reached"""
    medias = anilist.post(anilist.SEARCH_QUERY,{"search": title, "format": work_type}).get("media") or []
    if not medias:
        return pd.DataFrame()

    df = pd.DataFrame([anilist.build_row(m) for m in medias])
    return helpers.fill_season(helpers.fill_season_year(helpers.clean_invalid(df)))


def _int(value):
    return None if pd.isna(value) else int(value)


def _staff_names(value):
    """'Name (Role; eps 1-3);Name2 (Role)' -> ['Name', 'Name2'], roles removed before splitting as in training,
    since a role can hold a ';'"""
    if not isinstance(value, str):
        return []
    return [n for n in dict.fromkeys(n.strip(" )") for n in _split(re.sub(r"\([^)]*\)", "", value))) if n]


def from_anilist(row):
    """a row of fetch -> work, the dict both the search and the manual entry fill"""
    return {
        "type": row["type"],
        "source": row["source"] if row["source"] in SOURCES else "UNKNOWN",
        "episodes": _int(row["episodes"]),
        "duration": _int(row["duration"]),
        "season": None if pd.isna(row["season"]) else row["season"],
        "season_year": _int(row["season_year"]),
        "has_english_title": bool(pd.notna(row["english_title"])),
        "is_adult": bool(row["is_adult"]),
        "country_of_origin": row["country_of_origin"],
        "relations": [r for r in RELATIONS if pd.notna(row[r])],
        "main_staff": _staff_names(row["main_staff"]),
    } | {field: _split(row[field]) for field in LIST_FIELDS if field != "main_staff"}


def missing(work):
    return [field for field in REQUIRED if work[field] is None]


def _joined(names):
    return ";".join(names) or np.nan


def to_features(work):
    """work -> the one row DataFrame the model expects, transformed like clean.ipynb does"""
    # not deduplicated after the aliases, as in training
    sites = [SITE_ALIAS.get(s, s) for s in clean_names(work["streaming_sites"])]
    row = {
        "type": work["type"],
        "episodes": np.nan if work["episodes"] is None else float(work["episodes"]),
        "episode_duration_min": np.nan if work["duration"] is None else float(work["duration"]),
        "source": work["source"],
        "release_season": work["season"],
        "release_year": float(work["season_year"]),
        "main_staff": _joined(clean_names(work["main_staff"])),
        "is_adult": int(work["is_adult"]),
        "main_studios": _joined(clean_names(work["main_studios"])),
        # hentai was dropped in training, is_adult carries the same information
        "genres": _joined([g for g in clean_names(work["genres"]) if g != "hentai"]),
        "tags": _joined(clean_names(work["tags"])),
        "country_of_origin": work["country_of_origin"],
        **{f"is_{r}": int(r in work["relations"]) for r in RELATIONS},
        "streaming_sites": _joined(sites),
        "has_english_title": int(work["has_english_title"]),
        "n_streaming_sites": len(sites),
        "n_studios_involved": len(clean_names(work["studios"])),
    }
    # object, so a list column that is only nan still works with the encoders' .str
    return pd.DataFrame([row], columns=FEATURES).astype({col: object for col in LIST_FEATURES})


@st.cache_resource
def model():
    return joblib.load(MODEL_PATH)


def predict(work):
    return float(np.clip(model().predict(to_features(work))[0], 0, 100))


@st.cache_data(show_spinner=False)
def suggestions(path):
    """names seen in the historical csv for each list field, most common first"""
    raw = pd.read_csv(path, usecols=LIST_FIELDS)
    out = {field: raw[field].map(_split).explode().dropna().value_counts().index.tolist()
           for field in LIST_FIELDS if field != "main_staff"}
    staff = raw["main_staff"].map(lambda v: [name for name, _ in _parse_staff(v)]).explode().dropna()
    out["main_staff"] = staff.value_counts().index.tolist()
    return out


if __name__ == "__main__":
    assert clean_names(["Slice of Life", "slice-of-life", "  ", "Kyoto Animation"]) == ["kyotoanimation", "sliceoflife"]
    assert invalid_names(["MAPPA", "!!"]) == ["!!"]
    base = BLANK | {"type": "TV", "source": "MANGA", "season": "FALL", "season_year": 2026, "country_of_origin": "JP",
                    "has_english_title": True, "is_adult": False}
    features = to_features(base | {"genres": ["Hentai", "Action"], "relations": ["sequel"],
                                   "streaming_sites": ["Bilibili TV", "bilibili", "Prime Video"]})
    assert list(features.columns) == list(model().feature_names_in_)
    assert features["genres"].item() == "action" and features["n_streaming_sites"].item() == 3
    assert features["streaming_sites"].item() == "bilibili;bilibili;amazonprimevideo"
    assert features["is_sequel"].item() == 1 and features["is_prequel"].item() == 0
    assert pd.isna(features["main_staff"].item()) and pd.isna(features["episodes"].item())
    print("ok", predict(base), predict(base | {"episodes": 13}))
