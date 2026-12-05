# GapMiner · AI 学术缺口挖掘助手

在网页中上传一批 PDF 或 ZIP，输入研究想法，获取带原文引句与物理页码的证据卡、候选缺口、选题和反证审核结果。点击「免 Key 体验 Demo」可回放《AI就业文献PDF.zip》的分析。58 份 PDF 中选取了 24 条可定位的引文，4 个候选选题经反证后保留 3 个。播放无需 Key，结果页可查看筛读过程、文献清单或导出报告。持有同一份 ZIP 时，可关联原件并从证据卡打开原页。

## 部署到 GitHub Pages

直接双击解压后的 `index.html` 即可离线播放案例、查看证据和导出报告。首页和 Demo 结果页的「追加文献 · 功能预览」用一份模拟论文展示旧证据复用、文献合并与选题复核。真实分析目前按整批提交。

1. 解压完整包，把 **解压目录里的内容**上传到 GitHub 仓库的 `main` 分支。打开仓库首页就应看到 `index.html`，旁边有 `app`、`engine`、`vendor`、`demo.json` 和 `.nojekyll`。在 macOS 的 Finder 中按 ⇧⌘. 可以看到 `.nojekyll`。
2. 在仓库打开 **Settings → Pages**，选择 **Deploy from a branch**，分支选择 **main**，文件夹选择 **/(root)**，点击 **Save**。
3. 等 GitHub Pages 显示 **Visit site** 后，打开并提交该网址。默认项目网址为 `https://用户名.github.io/仓库名/`，页脚的「项目源码」会自动指向对应仓库。[GitHub Pages 发布设置](https://docs.github.com/zh/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)

包内已附前端、分析源码和运行依赖。Pages 只需提供静态文件。也可在解压目录开启任意静态文件服务，用 localhost 在本机预览，例如运行 `python3 -m http.server 8080` 并打开 `http://localhost:8080/`。通过 HTTPS 或 localhost 打开，以启用浏览器数据库、Web Worker 和文件摘要检验。

## 真实分析与保存

- 在「模型配置」中输入自己的兼容 Chat Completions 的 HTTPS 接口、模型名与 Key。服务商需要允许来自网页的跨域请求（CORS）并接受 `Authorization` 请求头。Key 只留在当前网站、当前浏览器标签页的会话设置中，请勿将它提交到仓库。
- 从本地选择 PDF 或 ZIP。首次真实分析会加载随站点发布的分析引擎。在浏览器后台读取 PDF 文本，模型逐篇取证，程序按原页核对逐字引句。大批材料同时处理至多 4 篇，综合阶段最多选取 50 张卡，最后回查本批原文中的反证。
- 扫描件优先尝试文本层。启用 OCR 后，少于 80 字符的文献采用视觉转写，每篇最多采样前后共 6 页，各页保留物理页码。关闭 OCR 会跳过扫描件，继续处理可读文献。
- 分析完成后自动写入本站在当前浏览器中的 **IndexedDB**。回到同一网址、同一浏览器配置文件即可从工作台底部的「已保存的分析」打开。完整报告、证据卡及待审选题的必要原页文字随记录保存。重新打开、导出、查看旧报告免用 Key。相同文件、顺序、研究想法与模型设置会复用已保存的报告。查看整张 PDF 原页时可重新关联原件。
- 如需在另一台设备查看，或准备清除站点数据，可先「导出 Markdown」留一份副本。无痕窗口的记录会随该次无痕会话结束而清除。在新浏览器选择「保存旧版报告」即可查看原报告全文。要重新核查旧报告中的待审选题，请选择「从旧报告继续核查」并提供同批原件。

## 文件

`index.html` 是工作台，`app/` 负责浏览器存储、任务与模型请求，`engine/` 提供真实的 PDF 解析、证据校验与反证审核源码。`vendor/` 中的 WebAssembly 和 Python 包由浏览器按需加载。模型调用按你的服务商计费。内置 Demo 数据在 `demo.json`。
