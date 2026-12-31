# VL Web → Vela 原生播放器受限播放票据对接契约

## 一、票据签发接口响应格式（Vela 侧确认）

```json
{
  "ok": true,
  "playback_token": "<4~6h 仅限当前 space + work_id 的受限 X-Emby-Token>",
  "expires_in": 14400,
  "space": "regular",
  "work_id": "<uuid>",
  "emby_item_id": "<32位hex>",
  "emby_prefix": "/regular/emby",
  "endpoints": {
    "lan": "http://192.168.31.107:18097",
    "tailscale": "http://100.81.109.17:18097",
    "public": "https://..."
  },
  "resume_ticks": 0,
  "stream_key": null
}
```

## 二、安全与权限约束

1. **严格最小权限**：`playback_token` 仅允许访问签发时绑定的 `(space, work_id)` 的：
   - `GET {emby_prefix}/Items/{id}`
   - `GET/POST {emby_prefix}/Items/{id}/PlaybackInfo`
   - `GET {emby_prefix}/Videos/{id}/stream*` / `original.*`
   - `GET {emby_prefix}/StreamProxy/{key}`
   - `GET {emby_prefix}/Items/{id}/Images/*`
   - `GET {emby_prefix}/Videos/{id}/*/Subtitles/*`
   - `POST {emby_prefix}/Sessions/Playing*`（仅回写该作品进度）
   - 拒绝列表遍历、其他作品、其他空间及任何管理/设置接口。
2. **有效期与吊销**：默认 `14400` 秒（4h），区间 `4~6h`；日志中统一脱敏 `playback_token`。
3. **动态地址来源**：`endpoints` 从服务端配置读取（`VL_MOUNT_LAN_HOST` / `VL_MOUNT_TAILSCALE_HOST` / `VL_PUBLIC_BASE_URL`），未配置 `public` 返回 `null`；绝不在前端硬编码个人 IP。
4. **单位**：`resume_ticks` 采用 Emby 标准 ticks（1 秒 = `10_000_000` ticks）。
