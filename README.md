# hamp2thb

把 [hamp.ai](https://hamp.ai)（同人电子目录平台）的展会摊位列表，转换成
[THBWiki](https://thwiki.cc) 现行的 `{{摊位列表}}` / `{{摊位信息}}` 模板代码，
并准确统计摊位数与社团数。

> 现有在线工具 `tool.thwiki.cc/event` 尚未跟进模板改版（多出「宣传」「备注」两列、
> 废弃「活动系列」参数），且合同展的子活动需要各自建词条。本项目按现行模板输出。

作者：**VincentDirac** · 许可：[MIT](LICENSE)

---

## 特性

- **合同展按子活动拆开**：京都合同 → 求代目的红茶会 / 科学世纪的露天咖啡座 / 蓬莱Kaleidoscope / 文文。新闻友人集会，各自一个摊位表
- **自动匹配词条与届次**：读 `{{展会单届}}` 的日期，找到对应届次，给出应写入的页面名（如 `求代目的红茶会/第15届摊位`）
- **照抄官方写法**：摊位号 `文-01,02`、`EX-01-04`、`弾1`、`火1,2` 原样输出，不补零、不改逗号/连字符
- **摊位数 / 社团数分开算**：连摊、连号区间按实际格数计摊；社团按名字去重
- **合摊只当候选，不自动拆**：团名里的 `& + / ×` 完全可能就是名字本身，程序列出候选并用「现有页面同摊位号的行数」当旁证，由人一键拆分
- **本地网页界面**：右上角下拉框选择主题（跟随浏览器/浅色/深色，默认跟随浏览器）与语言（中文/English），左表右代码，可复制、可下载
- **零依赖**：只用 Python 3.8+ 标准库；另提供免装 Python 的单文件 `hamp2thb.exe`（Releases 下载）

## 快速开始

```
python hamp2thb.py --serve
```

或在 Windows 上直接双击 **`启动网页.bat`**（会自动找 `python` / `py -3` 并打开浏览器）。
浏览器里粘贴展会链接（如 `https://hamp.ai/event/kyouto2026`），右侧即出 wikitext。

黑窗口不要关，关掉服务就停了；重复双击只会再开一个浏览器页，不会起第二个服务。

### 免安装 exe（Windows，不需要装 Python）

从 [Releases](https://github.com/VincentDirac/hamp2thb/releases) 下载 `hamp2thb.exe`，**双击**即打开网页界面（没有任何参数时默认启动网页服务并打开浏览器），用法与脚本版完全一致：

```
hamp2thb.exe                       ← 双击：打开网页界面
hamp2thb.exe kyouto2026 --split-dir 输出-京都合同2026
hamp2thb.exe --help
```

自己打包：装好 Python 与 `pip install pyinstaller` 后双击 `build_exe.bat`，产物在 `dist\hamp2thb.exe`（单文件约 9 MB）。

## 命令行

```bash
# 按子活动分别写成多个 .wiki（合同展最常用）
python hamp2thb.py kyouto2026 --split-dir 输出-京都合同2026

# 合并成一张表
python hamp2thb.py kyouto2026 --out all.wiki

# 只导出数据
python hamp2thb.py kyouto2026 --csv booths.csv --json event.json

# 确认合摊后拆分（多个摊位号用分号隔开，因为摊位号自己带逗号）
python hamp2thb.py kyouto2026 --split-dir out --split-booth "求-23,24;封-26"

# 排除非社团条目（事务局、准备会之类）
python hamp2thb.py kyouto2026 --exclude "事務局|準備会"
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--split` / `--split-dir DIR` | 按子活动分别输出到 stdout / 多个文件 |
| `--sort auto\|natural\|none` | 排序：区块顺序（默认）/ 摊位号 / 原始顺序 |
| `--sites N` | 每个社团最多几个官网链接（官网 > Pixiv > X） |
| `--compact` | 精简列（省略空的官网、宣传、备注行；拆分合摊时备注有内容会保留） |
| `--no-site` | 不输出官网列 |
| `--no-source` | 不写「摊位列表参考来源：」那一行 |
| `--no-range` | 连号区间不展开，直接用 hamp 的摊位数 |
| `--split-booth-number` | 摊位号拆成逐摊一行（默认照抄官方写法） |
| `--split-booth "求-23,24;封-26"` | 只拆指定的摊位（确认合摊后用） |
| `--split-joint` | 把所有候选都拆开（不推荐：团名里的 `&`／`×` 会被误拆） |
| `--exclude REGEX` | 按正则排除社团（例：排除事务局类条目，见下） |
| `--edition N` / `--title T` | 指定活动届数 / 模板标题 |
| `--no-thbwiki` | 跳过词条匹配（离线、调试用） |

## 项目结构

```
hamp2thb.py               主程序（抓取、匹配、生成、本地网页服务）
启动网页.bat              Windows 双击启动网页界面
build_exe.bat             用 PyInstaller 打包成单文件 hamp2thb.exe
examples/                 一份成品示例（文文第17届）
CHANGELOG.md              版本记录
LICENSE                   MIT
```

环境：Python 3.8+，无第三方依赖。

## 口径说明

- **摊位数**：按 hamp 的 `spaceCount` 累加；源数据写成区间（`EX-01-04`、`夢6-7`）时按实际格数计。
  场地配置图确认过 `EX-01-04` 是连续四摊，`--no-range` 可关掉这条规则。
- **社团数**：按社团名去重；合摊（`A＆B` 一个摊位）默认按 **1 家**计，所以社团数通常略小于真实值，
  摊位数更可靠。
- **合摊候选**：按分隔符分三档，只提示、不自动改。开头或结尾的分隔符算相邻团名的一部分（`常葉日和＆LOW＋` → `常葉日和` / `LOW＋`）。
  - 高：全角 `＆`、两侧留空格的 `&`（几乎只用于两家并列）
  - 中：全角 `＋`（常作名字后缀，如 `LOW＋`）、顿号 `、`、空格 `x/×`、`vs`、空格 `/`、全角 `，`、半角 `,`、裸 `&`
  - 低：`and/or/with`、全角 `／`、裸 `/`、间隔号 `・`、`と`
- **参考来源**：生成的表首行会写 `摊位列表参考来源：<hamp 链接>`，子活动带 `?subEvent=<子活动名>`。

## 输出示例

见 [`examples/文文。新闻友人集会_第17届摊位.wiki`](examples/文文。新闻友人集会_第17届摊位.wiki)：

```
摊位列表参考来源：https://hamp.ai/event/kyouto2026?subEvent=文々。新聞友の会
{{摊位列表|
|活动届数 = 17
|摊位 = 
{{摊位信息|
|摊位编号 = 文-01,02
|社团页面 = 京都文々。新聞社
|官网 = https://bunbunmaru-np.com/2026kikaku.htm 官网
}}
```

## 已知限制

- 摊位号以 hamp 的当前数据为准。THBWiki 页面有时没跟上 hamp 的数据更新
  （例如同一家社团在页面记 `部-03,04`、在 hamp 记 `部-05,06`），重新抓取即可对上，
  这不是解析差异。程序会在报告里对比页面记载的摊位数与本次算出的摊位数（网页版显示差额），
  对不上时说明页面该更新了
- THBWiki 词条名与 hamp 子活动名不一定字面相同（`時砂夢星2` ↔ `时砂梦星`），
  匹配失败时报告会给出提示，可手工改页面名
- 只覆盖 THBWiki 现行模板；模板若再改版，需同步 `build_wikitext`

## English

`hamp2thb` converts booth lists from [hamp.ai](https://hamp.ai) events into
THBWiki's current `{{摊位列表}}` wikitext, splitting multi-event conventions by
sub-event, matching the right wiki page/edition, and counting booths and circles
separately. Pure Python 3.8+ standard library, plus a local web UI with theme
following the system by default (System / Light / Dark) and a zh/en toggle.

```bash
python hamp2thb.py --serve          # local web UI
python hamp2thb.py kyouto2026 --split-dir out
```

On Windows, a standalone `hamp2thb.exe` (no Python needed) is attached to
[Releases](https://github.com/VincentDirac/hamp2thb/releases); double-click it to
open the web UI, or pass the same CLI arguments as the script.

MIT License · by VincentDirac
