修复一个控制面 bug 并补测试。

现象:AG-UI 前端因网络重试向 /approve 或 /tool_result 重复提交时,有时拿到 409,
有时在 durable history 里看到重复事件,并发时结果不确定。

请找出正确语义并修复,保持全套测试通过(与正确语义矛盾的旧测试应更新)。
测试命令:uv run --group dev python -m unittest discover tests(可按模块跑子集)。
完成后用 git 提交你的改动。
