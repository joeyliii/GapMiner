# 第三方组件

本包附带以下上游发行文件。Python wheel 内保留各包的许可证与版权声明，运行时的许可证位于 `vendor/`。

- Pyodide 0.29.3，浏览器版 CPython 3.13.2 及运行时标准库。[Pyodide 发行源码](https://github.com/pyodide/pyodide/tree/0.29.3) · [CPython 源码](https://github.com/python/cpython/tree/v3.13.2)
- pypdf 7.2.0，PDF 文本层提取。[pypdf 源码及许可证](https://github.com/py-pdf/pypdf/tree/7.2.0)
- PyMuPDF 1.26.3 及 MuPDF，扫描页渲染。分发的 wheel 为 Pyodide 对应的原版构建。[PyMuPDF 发行源码与 AGPL 许可证](https://github.com/pymupdf/PyMuPDF/tree/1.26.3) · [MuPDF 源码](https://github.com/ArtifexSoftware/mupdf)
- Pydantic、pydantic-core、typing-extensions、typing-inspection、annotated-types，负责验证证据与审核数据。精确版本、依赖和摘要见 `vendor/pyodide-lock.json`。[Pydantic](https://github.com/pydantic/pydantic) · [Pyodide 包构建配方](https://github.com/pyodide/pyodide-recipes)
