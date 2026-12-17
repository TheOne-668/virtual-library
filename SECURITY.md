# 安全说明

## 部署安全

- **不要把 Virtual Library 直接暴露到公网。** 它按内网/VPN 使用设计：默认用户名 `owner`、密码可留空（内网免密）。外网访问请走 Tailscale / WireGuard 等 VPN，或在反向代理上加鉴权并给管理员设强密码。
- `.env` 含数据库密码与 API Token，权限保持 600，不要提交进 git、不要发给别人。
- Emby API Key、MoviePilot Token、TMDB Key、Trakt 凭据只存本机配置，接口永不回显明文；怀疑泄露时去对应服务后台轮换。

## 报告漏洞

发现安全问题请私下联系维护者（GitHub 仓库的 Security Advisories 或私信），不要先公开 Issue。写清版本、影响范围与复现方式（脱敏后）。我们会尽快确认并修复，修复发布后再公开细节。
