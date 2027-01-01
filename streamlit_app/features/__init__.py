# Features 模块
# 本文件须保持零重依赖：data_pipeline.py 为装守卫会导入它（见下），任何重 import 都会被拖进数据层。
from features.mini_racer_guard import install as _install_mini_racer_guard

# akshare 在函数体内临时 py_mini_racer.MiniRacer()（V8）；异常路径下要等循环 GC 才释放，而 GC 可在
# 任意线程触发 → 跨线程 mr_free_context 段错误（2027-01-01 CI run 53103049646）。任何 features.* 模块
# 导入前装上守卫，页面 / 脚本 / 测试无论从哪个入口进来都覆盖到（app.py 与各页面都导入 features.*）。
_install_mini_racer_guard()
