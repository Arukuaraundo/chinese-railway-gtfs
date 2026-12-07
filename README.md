# 中国铁路原生 GCJ-02 轨线库（Arukuaraundo Fork）

本仓库 Fork 自 [wensimehrp/chinese-railway-gtfs](https://github.com/wensimehrp/chinese-railway-gtfs)，遵循原仓库 **CC BY 4.0** 协议（详见 [LICENSE](./LICENSE)），运行数据由 [RailGo-Parser](https://github.com/RailGoApps/RailGo-Parser) 获取。

## Fork 改造说明

原仓库在 GitHub Actions 中执行 `gen_gtfs.py` 时，需要将数百万轨线点由 `GCJ-02` 反向迭代转为 `WGS-84`，容易触及 6 小时超时上限。

本 Fork 面向国内地图（高德 / 腾讯 / 微信小程序 `<map>`）原生 **GCJ-02** 坐标需求做了轻量化改造：
- 保留上游 `scrape.py` 抓取 `export/railgo.sqlite`；
- 新增 [export_gcj02_tracks.py](./export_gcj02_tracks.py)，跳过 `WGS-84` 转换，直接对原生 `GCJ-02` 轨线去重并执行 18m Douglas-Peucker 保拐点抽稀，十秒级产出精简 SQLite 库 `rail_tracks_gcj02.sqlite.gz` 并发布至 GitHub Releases；
- 定时更新频率调整为**每周一次**（北京时间周一凌晨 02:00），同时保留 `workflow_dispatch` 手动触发。

## 产物结构（`rail_tracks_gcj02.sqlite`）

- `meta`：生成时间、坐标系（`GCJ-02`）、车次与唯一轨线统计；
- `shapes(shape_id, point_count, polyline)`：去重并抽稀后的原生 GCJ-02 `"lng,lat;lng,lat"` 轨线；
- `trains(train_no, train_code, raw_number, shape_id, stops_json)`：按标准化车次号（含 `/` 拆分的双车次）索引；
- `station_trains(station_name, train_no, stop_seq)`：按标准化站名建索引，便于调图未命中车次号时按起止站秒查同走廊车次。

最新产物固定下载地址：
`https://github.com/Arukuaraundo/chinese-railway-gtfs/releases/latest/download/rail_tracks_gcj02.sqlite.gz`
