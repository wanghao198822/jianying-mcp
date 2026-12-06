## Summary / 改动摘要

Describe the problem, changes, and expected behavior. / 说明问题、改动及预期行为。

## Test results / 测试执行结果

Run from the repository root and paste the final test count, duration, and result. / 在仓库根目录执行，填写最终用例数、耗时与结果。

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -W error -m unittest discover -s tests -v
```

## Contributor checklist / 贡献者自检清单

- [ ] New `src/jianying_mcp/*.py` files include the MPL-2.0 Exhibit A header. / 新增 `src/jianying_mcp/*.py` 文件均含 MPL-2.0 Exhibit A 头。
- [ ] No compiled binaries, bytecode, or build artifacts are included. / 未包含编译二进制、字节码或构建产物。
- [ ] No private information, personal paths, drafts, or source media are included. / 未包含隐私信息、个人路径、草稿或原始素材。
- [ ] No desktop pixel grabs or visual recognition calls are added. / 未新增桌面图像抓取或视觉识别调用。
- [ ] The test command above passed with no warnings. / 上述测试命令零警告通过。
