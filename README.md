# Virtual Library 虚拟媒体库

Virtual Library 虚拟媒体库：把 Emby 媒体库登记成虚拟影视库，三模式挂载、多用户、智能片单，Docker 一键安装。

## 定位

Virtual Library 是一个虚拟媒体库工具，可以把 Emby 媒体库登记成虚拟影视库，帮助集中管理和使用影视资源。

## 功能

- 把 Emby 媒体库登记成虚拟影视库
- 三模式挂载
- 多用户管理
- 智能片单
- Docker 一键安装

## 三模式

提供三种挂载模式，可根据不同的媒体库登记和使用场景选择合适的模式。

## 多用户与权限

支持多用户使用，并采用三级权限体系，不同权限等级的用户拥有不同的操作权限。

## 试用

全功能试用3个月。

## 安装

### Docker

```bash
docker pull ghcr.io/theone-668/virtual-library:latest
```

### Docker Compose 一键安装

使用 Docker Compose 一键安装：

```yaml
services:
  virtual-library:
    image: ghcr.io/theone-668/virtual-library:latest
    container_name: virtual-library
    restart: unless-stopped
```

## 支持与交流

- 客服 bot：@VirtualLibrarySupport_bot
- 交流群：https://t.me/+zPvwa6XpIU5mYTk1
