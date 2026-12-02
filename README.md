# pairwise-ssr-hydration-mismatch

## 领域

应用开发

## 主题

服务端渲染水合一致性

## 说明

时间按注入基准、列表按稳定排序、事件按可重放队列。

## 目录

- `fullstack/__init__.py`
- `fullstack/hydration.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_hydration.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
