from pathlib import Path

import matplotlib
from matplotlib import font_manager

matplotlib.use("Agg")
import matplotlib.pyplot as plt

font_path = "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"
font_manager.fontManager.addfont(font_path)
font_name = font_manager.FontProperties(fname=font_path).get_name()
plt.rcParams["font.family"] = font_name
plt.rcParams["axes.unicode_minus"] = False

fig, ax = plt.subplots(figsize=(8, 4), dpi=120)
ax.set_title("InsightAgent 沙箱中文渲染验收")
ax.set_xlabel("业务领域")
ax.set_ylabel("订单数量")
ax.bar(["销售", "生产", "采购", "财务"], [121317, 4528, 4012, 31465])
fig.tight_layout()
output = Path("/workspace/output/sandbox_chinese_check.png")
fig.savefig(output)
plt.close(fig)
print(f"Chinese PNG rendered: {output}")
