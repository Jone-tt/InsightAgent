import atexit
import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib import font_manager

_METRICS = []
_FONT_PATH = "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"
if Path(_FONT_PATH).is_file():
    font_manager.fontManager.addfont(_FONT_PATH)
    plt.rcParams["font.family"] = font_manager.FontProperties(fname=_FONT_PATH).get_name()
plt.rcParams["axes.unicode_minus"] = False


def load_df(name):
    if Path(name).name != name or not name.endswith(".parquet"):
        raise ValueError("load_df expects a Parquet basename")
    return pd.read_parquet(f"/work/input/{name}")


def record_metric(metric_id, entity, metric, period, value, unit, source_artifact):
    _METRICS.append(
        {
            "metric_id": str(metric_id),
            "entity": str(entity),
            "metric": str(metric),
            "period": str(period),
            "value": value,
            "unit": str(unit),
            "source_artifact": str(source_artifact),
        }
    )


def save_chart(fig, name):
    normalized = name[:-4] if name.lower().endswith(".png") else name
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", normalized):
        raise ValueError("chart name may contain only letters, digits, underscore and hyphen")
    output = Path(f"/work/output/chart_{normalized}.png")
    fig.savefig(output, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return str(output)


def _flush_metrics():
    Path("/work/output/metrics.json").write_text(
        json.dumps(_METRICS, ensure_ascii=False, default=str),
        encoding="utf-8",
    )


atexit.register(_flush_metrics)
