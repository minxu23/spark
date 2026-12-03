"""每个账号的私有库（云端第 2 步方案 2.4 节、3.5 节、第 5 节）。

- vaults.py：私有库在哪（locate，唯一拼 users/<账号 id>/ 的地方）、骨架（skeleton）、建库（ensure）、库锁。
- files.py：清单、读、带条件的写、删进回收区、名字规则、用量。

这一批不含接口；接口在第 4 批（cloud/api/private.py）。worker、processing 不导入这里（第 2 步没有私有任务）。
"""
