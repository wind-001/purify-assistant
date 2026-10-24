# docs/

## purify-assistant/ — 源码导读阅读站

用 `progressive-code-reader` skill 为 [wind-001/purify-assistant](https://github.com/wind-001/purify-assistant)(仿 360 加速球的 Windows 进程清理工具,基于提交 `345f35e`)生成的渐进式代码导读:

- **[reader.html](purify-assistant/reader.html)** — 最终交付物,单文件阅读站,双击打开即可。左栏是中文导读文章,右栏代码面板随阅读进度逐步"敲出"真实源码。
- `article.md` — 导读文章(23 个 checkpoint 锚点)
- `lesson.config.json` — 每个锚点对应的代码切片配置
- `src/` — 源码的教学副本,scanner.py / ui.py 里插入了 `#region` 切片标记
- `purify-assistant/docs/` — 阅读站内部引用的项目截图(构建包自带,与根目录 `docs/` 的三张截图同源)

重新构建:

```bash
node <skill目录>/scripts/build.mjs docs/purify-assistant --check   # 校验快照只增不写
node <skill目录>/scripts/build.mjs docs/purify-assistant           # 重新生成 reader.html
```
