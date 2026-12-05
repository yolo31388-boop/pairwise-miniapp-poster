# pairwise-miniapp-poster

## 领域

应用开发

## 主题

小程序分享海报生成

## 说明

文字按宽度换行、二维码按安全区、导出按像素比。

## 目录

- `web/__init__.py`
- `web/poster.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_poster.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
