## 扫描与导入提速

- 扫描时按日期逐步显示文件数，读取较慢时自动并发。扫描结束后可勾选日期、填写后缀，编辑后缀时省去整页刷新。
- MOV、MP4 和 M4V 优先直接读取 Apple、XMP、容器和轨道日期，疑难文件继续由 ExifTool 批量解析。
- 连续导入大文件时，复制下一份的同时回读校验上一份。仍逐个执行 SHA-256 校验，通过后才使用正式文件名。
- 修复同名文件编号不连续时重复导入的问题。减少导入和清理时的重复路径查询，删除前仍核对两端的文件身份与属性。

[查看测试结果与适用范围](https://github.com/Oblivionis-ling/copyer/blob/v1.6.0/docs/v1.6.0/VALIDATION.md)

Windows 10 / 11 x64 用户请下载 `Copyer-v1.6.0-Windows-x64.zip`，完整解压后运行 `Copyer.exe`，保留旁边的 `_internal` 文件夹。
