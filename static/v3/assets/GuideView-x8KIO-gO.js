import{d as b,o as x,c as d,a as t,b as s,t as r,F as g,p as w,n as h,E as k,w as m,e as v,g as z,_ as p}from"./index-B0zFGyD1.js";const a=[{id:"guide-01",title:"一、架构冻结宪法与五层解耦总体架构（V3.5 冻结基线 · C1–C24 全量契约）",html:`<div class="freeze-grid">
          <div class="freeze-card redline">
            <div class="v-num" style="color:#fca5a5">ARCHITECTURE FROZEN · 六大冻结红线（严禁擅改）</div>
            <h3>今后无论谁接手，大骨架保持不动</h3>
            <ul>
              <li><b>三空间物理硬隔离</b>：常规 <code>/regular</code>、午夜 <code>/midnight</code>、AV <code>/AV</code> 独立鉴权与物理海报目录（<code>POSTER_DIR/{space}/</code>），永不恢复 <code>/full</code>；AV 代码层永久禁连 TMDB / Trakt。</li>
              <li><b>永久 <code>work_id</code> 资产账本</b>：绝不退回 Emby <code>ItemId</code> 当主键；跨服聚合走 <code>ResourceVersion</code> + <code>av_work_identifiers</code>。</li>
              <li><b>人工锁最高优先 + 只增不减 + 墓碑可控清理 + 零密钥防灾</b>：自动同步永不删库；回收站支持按原因/分类筛选及手动彻底清除（默认留防复活指纹，可选解除防复活）；备份永不含明文密钥。</li>
              <li><b>单轨队列 + 收藏分级 + 评分金字塔 + PG 短事务红线</b>：VL Web/三虚拟服/AV 双服/≥8 分均为真收藏 <code>loved</code>；9 分及以上或重刷进百看不厌；外网请求/探源/WebDAV 严禁持 DB 事务（防 60s <code>idle-in-transaction</code>）。</li>
            </ul>
          </div>
          <div class="freeze-card extend">
            <div class="v-num" style="color:#6ee7b7">SAFE EXTENSION · 允许自由演进区</div>
            <h3>所有增量迭代均在扩展层内完成（详见根目录 <code>ARCHITECTURE.md</code>）</h3>
            <ul>
              <li><b>前端体验层</b>：Vue 3 / TS 交互、三空间筛选条、统一分页、卡片视觉与各空间语义文案精修。</li>
              <li><b>可插拔适配器层</b>：<code>backend/app/adapters/</code> 下新增或替换元数据 / 高清海报 / 订阅 Provider，无单一外部服务硬绑定。</li>
              <li><b>策略与治理层</b>：分类规则细调、选线测速与缓存调优、按领域拆分子路由（禁止继续无限膨胀超大单文件）。</li>
            </ul>
          </div>
        </div>
        <div class="vision-grid">
          <div class="v-card"><div class="v-num">VISION 01 · 资产永生</div><h3>片源与个人记录彻底解耦</h3><p>0 实体视频文件，只存永久 UUID、TMDB/IMDb/豆瓣/番号/GCID、本地离线海报、1–10 整分、置顶/重刷、历史与智能片单；换盘换服外服跑路资产零丢失。</p></div>
          <div class="v-card"><div class="v-num">VISION 02 · 三轨智能影院</div><h3>全自动流转与三空间硬隔离</h3><p>模式 A 队列全自动流转；<b>常规 / 午夜 / AV</b> 三独立虚拟服 + 分空间独立账密与自定义隐蔽路径，彻底取消 <code>/full</code> 全库聚合与客厅开关。</p></div>
          <div class="v-card"><div class="v-num">VISION 03 · 播放器原生映射</div><h3>五大入口汇聚，Vidora 1:1 秒播</h3><p>多基本盘托底 + 供源池按需聚合 + Trakt（仅影视）+ 豆瓣/IMDb/AI 导入；标准 Emby 协议输出场景合集、个人评分短评与四级自愈选线。</p></div>
          <div class="v-card"><div class="v-num">VISION 04 · 绝对掌控与防灾</div><h3>零密钥全状态快照，1 分钟复活</h3><p>离线海报零 DB 直出、三级墓碑防回流 + 每日零密钥分空间 JSONL 快照（排除凭据表并保留撤权水位），换新 NAS 完整可复现。</p></div>
        </div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 570" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="12" y="10" width="956" height="84" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" stroke-dasharray="5 4" />
            <text x="26" y="30" font-size="11.5" font-weight="600" fill="#94a3b8">客户端层（方案 A：不改 Vidora 代码，按三空间独立连接与独立凭据）</text>

            <g class="node-clickable" data-node="vidora_reg">
              <rect x="28" y="40" width="215" height="44" rx="7" fill="#141c2c" stroke="#60a5fa" stroke-width="1.6" />
              <text x="135" y="59" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Vidora · 常规服</text>
              <text x="135" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">/regular · 独立 ServerId &amp; 凭据</text>
            </g>
            <g class="node-clickable" data-node="vidora_mid">
              <rect x="259" y="40" width="215" height="44" rx="7" fill="#141c2c" stroke="#f472b6" stroke-width="1.6" />
              <text x="366" y="59" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Vidora · 午夜服</text>
              <text x="366" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">/midnight · 独立 ServerId &amp; 凭据</text>
            </g>
            <g class="node-clickable" data-node="vidora_av">
              <rect x="490" y="40" width="215" height="44" rx="7" fill="#141c2c" stroke="#a78bfa" stroke-width="1.6" />
              <text x="597" y="59" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Vidora · AV 服</text>
              <text x="597" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">/AV · 独立 ServerId &amp; 纯本地同步</text>
            </g>
            <g class="node-clickable" data-node="admin_ui">
              <rect x="725" y="40" width="228" height="44" rx="7" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-width="1.6" />
              <text x="839" y="59" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">VL 管理台（Web UI）</text>
              <text x="839" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">评分/片单/映射/缺源/审核/备份</text>
            </g>

            <line x1="135" y1="84" x2="135" y2="112" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />
            <line x1="366" y1="84" x2="366" y2="112" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />
            <line x1="597" y1="84" x2="597" y2="112" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />
            <line x1="839" y1="84" x2="839" y2="112" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />

            <rect x="12" y="114" width="956" height="84" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.4" />
            <text x="26" y="134" font-size="11.5" font-weight="600" fill="#60a5fa">第 1 层 · 协议网关与单一守门员（gateway/emby/ &amp; api/admin/）</text>

            <g class="node-clickable node-selected" data-node="authorize">
              <rect x="28" y="143" width="300" height="45" rx="7" fill="#141c2c" stroke="#f87171" stroke-width="1.8" />
              <text x="178" y="162" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">单一 authorize() 7 步守门员</text>
              <text x="178" y="179" text-anchor="middle" font-size="11.5" fill="#94a3b8">单 mode_scope + 字幕/图片/缓存全封口</text>
            </g>
            <g class="node-clickable" data-node="emby_gw">
              <rect x="344" y="143" width="360" height="45" rx="7" fill="#141c2c" stroke="#60a5fa" stroke-width="1.6" />
              <text x="524" y="162" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Emby 虚拟服务器网关（无业务仲裁）</text>
              <text x="524" y="179" text-anchor="middle" font-size="11.5" fill="#94a3b8">Views / 智能合集 / Resume投影 / PlaybackInfo</text>
            </g>
            <g class="node-clickable" data-node="admin_api">
              <rect x="720" y="143" width="233" height="45" rx="7" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-width="1.6" />
              <text x="836" y="162" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">管理台 API（强契约 Schema）</text>
              <text x="836" y="179" text-anchor="middle" font-size="11.5" fill="#94a3b8">独立 admin_tokens · 禁播禁写个人态</text>
            </g>

            <line x1="490" y1="198" x2="490" y2="224" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />

            <rect x="12" y="226" width="956" height="126" rx="10" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="26" y="246" font-size="11.5" font-weight="600" fill="#34d399">第 2 层 · 领域核心层（backend/app/domain/ · 零框架依赖，100% 可单测）</text>

            <g class="node-clickable" data-node="identity">
              <rect x="28" y="256" width="298" height="42" rx="7" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
              <text x="177" y="274" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Identity 身份域（统一ID）</text>
              <text x="177" y="290" text-anchor="middle" font-size="11.5" fill="#94a3b8">UUID · TMDB/IMDb/豆瓣/番号/GCID</text>
            </g>
            <g class="node-clickable" data-node="space_cls">
              <rect x="341" y="256" width="298" height="42" rx="7" fill="#141c2c" stroke="#f472b6" stroke-width="1.5" />
              <text x="490" y="274" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Space &amp; 分类与智能片单域</text>
              <text x="490" y="290" text-anchor="middle" font-size="11.5" fill="#94a3b8">午夜四级信号 · 有码/破解 · 18参规则引擎</text>
            </g>
            <g class="node-clickable" data-node="ledger">
              <rect x="654" y="256" width="299" height="42" rx="7" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
              <text x="803" y="274" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Asset Ledger 极简两轴账本</text>
              <text x="803" y="290" text-anchor="middle" font-size="11.5" fill="#94a3b8">查Emby有无 × 联订阅态 · 多基本盘</text>
            </g>

            <g class="node-clickable" data-node="personal">
              <rect x="28" y="304" width="298" height="40" rx="7" fill="#141c2c" stroke="#34d399" stroke-width="1.5" />
              <text x="177" y="321" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Personal 个人态/评分/模式A队列</text>
              <text x="177" y="337" text-anchor="middle" font-size="11.5" fill="#94a3b8">全员单轨 · 手动锁 · 待看/百看不厌/抑制</text>
            </g>
            <g class="node-clickable" data-node="projection">
              <rect x="341" y="304" width="298" height="40" rx="7" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
              <text x="490" y="321" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">写时投影引擎 Projection</text>
              <text x="490" y="337" text-anchor="middle" font-size="11.5" fill="#94a3b8">user_work_projection（一剧一条唯一源）</text>
            </g>
            <g class="node-clickable" data-node="routing">
              <rect x="654" y="304" width="299" height="40" rx="7" fill="#141c2c" stroke="#a78bfa" stroke-width="1.5" />
              <text x="803" y="321" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Line Routing 与四级自愈</text>
              <text x="803" y="337" text-anchor="middle" font-size="11.5" fill="#94a3b8">30天缓存 · 可见可选 · 切线审计 · 缺源中心</text>
            </g>

            <line x1="280" y1="352" x2="280" y2="378" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />
            <line x1="700" y1="352" x2="700" y2="378" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arrow)" />

            <rect x="12" y="380" width="956" height="92" rx="10" fill="#0d1320" stroke="#f5b942" stroke-width="1.4" />
            <text x="26" y="400" font-size="11.5" font-weight="600" fill="#f5b942">第 3 &amp; 4 层 · 同步引擎、PG Outbox 与可插拔适配器（sync/ &amp; adapters/）</text>

            <g class="node-clickable" data-node="sync_outbox">
              <rect x="28" y="410" width="246" height="52" rx="7" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
              <text x="151" y="431" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">sync_domain + Outbox + 熔断</text>
              <text x="151" y="449" text-anchor="middle" font-size="11.5" fill="#94a3b8">film/av/ignore · 读空熔断 · 回读</text>
            </g>
            <g class="node-clickable" data-node="ad_emby_mp">
              <rect x="288" y="410" width="166" height="52" rx="7" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-width="1.5" />
              <text x="371" y="431" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Emby &amp; MP</text>
              <text x="371" y="449" text-anchor="middle" font-size="11.5" fill="#94a3b8">基本盘 / 供源 / 订阅</text>
            </g>
            <g class="node-clickable" data-node="ad_av">
              <rect x="468" y="410" width="166" height="52" rx="7" fill="#141c2c" stroke="#a78bfa" stroke-width="1.5" />
              <text x="551" y="431" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">AV 独立链</text>
              <text x="551" y="449" text-anchor="middle" font-size="11.5" fill="#94a3b8">AV 基本盘 / AV 供源 / AVDB</text>
            </g>
            <g class="node-clickable" data-node="ad_douban">
              <rect x="648" y="410" width="150" height="52" rx="7" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
              <text x="723" y="431" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">豆瓣/IMDb/AI</text>
              <text x="723" y="449" text-anchor="middle" font-size="11.5" fill="#94a3b8">RSS/豆列/TMDB海报</text>
            </g>
            <g class="node-clickable" data-node="ad_trakt">
              <rect x="812" y="410" width="141" height="52" rx="7" fill="#141c2c" stroke="#f87171" stroke-width="1.5" />
              <text x="882" y="431" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Trakt（仅影视）</text>
              <text x="882" y="449" text-anchor="middle" font-size="11.5" fill="#f87171">代码层永久硬禁 AV</text>
            </g>

            <rect x="12" y="490" width="956" height="68" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="26" y="510" font-size="11.5" font-weight="600" fill="#94a3b8">第 5 层 · 基础设施底座（vl-app + vl-worker + PG 18 · 轻量无 Redis/MQ）</text>

            <g class="node-clickable" data-node="infra_db">
              <rect x="28" y="518" width="298" height="32" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
              <text x="177" y="539" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">PG 18 · Alembic 0006 · 跨服ID表</text>
            </g>
            <g class="node-clickable" data-node="infra_cache">
              <rect x="341" y="518" width="298" height="32" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
              <text x="490" y="539" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">SWR快照 + 零DB离线海报 + 分区缓存</text>
            </g>
            <g class="node-clickable" data-node="infra_vault">
              <rect x="654" y="518" width="299" height="32" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
              <text x="803" y="539" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">密钥 Vault (600/700) + 全量分区备份</text>
            </g>
          </svg></div>`},{id:"guide-02",title:"二、五大内容入口（含豆瓣/IMDb/AI 与离线海报）、多基本盘与库级大域分流",html:`<div class="note">整服默认继承 + 单库覆盖 <code>source_libraries.sync_domain ∈ {film, av, ignore}</code>；多基本盘（<code>owned_media</code>）决定可播，AV 主库 索引（<code>ledger_index</code>）仅建账标橙，供源池（<code>provider_stream</code>）绝不扫全库灌账。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 560" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_in" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <!-- 左侧：五大内容入口 -->
            <rect x="10" y="10" width="248" height="540" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="22" y="32" font-size="12.5" font-weight="600" fill="#f3f6fb">第一步：五大内容入口与来源角色</text>

            <rect x="20" y="44" width="228" height="86" rx="7" fill="#141c2c" stroke="#34d399" stroke-width="1.6" />
            <text x="30" y="63" font-size="11.5" font-weight="600" fill="#34d399">① 多基本盘（owned_media）</text>
            <text x="30" y="81" font-size="11.5" fill="#f3f6fb">• 绿联追更 Emby → domain = film</text>
            <text x="30" y="98" font-size="11.5" fill="#a78bfa">• AV 主库 Emby → domain = av</text>
            <text x="30" y="116" font-size="11.5" fill="#94a3b8">全量托底 · 判定「已入库可播」</text>

            <rect x="20" y="138" width="228" height="68" rx="7" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
            <text x="30" y="157" font-size="11.5" font-weight="600" fill="#f5b942">② 记账索引（ledger_index）</text>
            <text x="30" y="175" font-size="11.5" fill="#f3f6fb">• AV 主库 AV 索引 JSON（44,394 条）</text>
            <text x="30" y="193" font-size="11.5" fill="#94a3b8">仅建账标橙「VL未入库」，绝不标可播</text>

            <rect x="20" y="214" width="228" height="90" rx="7" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="30" y="233" font-size="11.5" font-weight="600" fill="#60a5fa">③ 供源池（provider_stream）</text>
            <text x="30" y="251" font-size="11.5" fill="#f3f6fb">• 影视基本盘 + 8 外服 + 外服 Pornemby</text>
            <text x="30" y="269" font-size="11.5" fill="#f87171">❌ 绝不扫全库灌进个人账本</text>
            <text x="30" y="287" font-size="11.5" fill="#94a3b8">仅按需挂播线 / 主动收藏历史才收编</text>

            <rect x="20" y="312" width="228" height="72" rx="7" fill="#141c2c" stroke="#f472b6" stroke-width="1.5" />
            <text x="30" y="331" font-size="11.5" font-weight="600" fill="#f472b6">④ Trakt 账号源（仅影视域）</text>
            <text x="30" y="349" font-size="11.5" fill="#94a3b8">观看时间线 / 逐集 / 想看 / 1–10 分 / 片单</text>
            <text x="30" y="367" font-size="11.5" fill="#f87171">✗ 代码层永久硬禁 Space.AV</text>

            <rect x="20" y="392" width="228" height="78" rx="7" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
            <text x="30" y="411" font-size="11.5" font-weight="600" fill="#f5b942">⑤ 豆瓣 / IMDb / AI 片单入口</text>
            <text x="30" y="429" font-size="11.5" fill="#94a3b8">豆瓣主页 RSS / 豆列 / IMDb / 文本 / Muse</text>
            <text x="30" y="447" font-size="11.5" fill="#f3f6fb">+ TMDB 刮削 + 本地离线海报缓存</text>
            <text x="30" y="463" font-size="11.5" fill="#94a3b8">基本盘未入库时记橙标「VL未入库」</text>

            <rect x="20" y="478" width="228" height="62" rx="7" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 3" />
            <text x="30" y="497" font-size="11.5" font-weight="600" fill="#f3f6fb">兼容单服混建库（开源/未来）</text>
            <text x="30" y="515" font-size="11.5" fill="#94a3b8">按库覆写：影视→film / 学习→av</text>
            <text x="30" y="531" font-size="11.5" fill="#94a3b8">家庭录像/测试库→ignore</text>

            <!-- 中间：库级大域判定闸口 -->
            <line x1="258" y1="120" x2="294" y2="140" stroke="#94a3b8" stroke-width="1.7" marker-end="url(#arr_in)" />
            <line x1="258" y1="350" x2="294" y2="180" stroke="#f472b6" stroke-width="1.4" marker-end="url(#arr_in)" />
            <line x1="258" y1="430" x2="294" y2="210" stroke="#f5b942" stroke-width="1.4" marker-end="url(#arr_in)" />

            <rect x="296" y="44" width="248" height="270" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.6" />
            <text x="310" y="68" font-size="12.5" font-weight="600" fill="#60a5fa">第二步：入口闸口与离线海报</text>
            <text x="310" y="87" font-size="11.5" fill="#94a3b8">resolve_library_sync_domain()</text>

            <rect x="308" y="100" width="224" height="46" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="318" y="119" font-size="11.5" font-weight="600" fill="#f3f6fb">优先读 source_libraries.sync_domain</text>
            <text x="318" y="136" font-size="11.5" fill="#94a3b8">NULL → 继承 source.default_sync_domain</text>

            <rect x="308" y="154" width="224" height="40" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="318" y="178" font-size="11.5" font-weight="600" fill="#f5b942">健康探针 + 读空/骤降≥30% 自动熔断</text>

            <rect x="308" y="202" width="224" height="52" rx="6" fill="#141c2c" stroke="#34d399" />
            <text x="318" y="221" font-size="11.5" font-weight="600" fill="#34d399">本地离线海报 + 墓碑拦截</text>
            <text x="318" y="239" font-size="11.5" fill="#94a3b8">NAS 盘零 DB 读图 + TMDB 兜底补图</text>

            <rect x="308" y="262" width="224" height="42" rx="6" fill="#141c2c" stroke="#f87171" />
            <text x="318" y="280" font-size="11.5" font-weight="600" fill="#f87171">Fail-Closed 硬隔离</text>
            <text x="318" y="296" font-size="11.5" fill="#94a3b8">av 域禁进常规/午夜 · 非法值→ignore</text>

            <!-- 下方：供源池旁路 -->
            <rect x="296" y="332" width="248" height="218" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.3" />
            <text x="310" y="356" font-size="12.5" font-weight="600" fill="#60a5fa">供源池旁路（零扫库压力）</text>
            <text x="310" y="378" font-size="11.5" fill="#94a3b8">1. 影视基本盘 / 8 外服 / 外部 Pornemby</text>
            <text x="310" y="398" font-size="11.5" fill="#94a3b8">2. 仅在打开详情 / 点播放时按需查询</text>
            <text x="310" y="418" font-size="11.5" fill="#94a3b8">3. 命中已有 work_id → 挂为播放备线</text>
            <text x="310" y="438" font-size="11.5" fill="#94a3b8">   （缓存无密钥落盘 30 天，无源 7 天）</text>
            <text x="310" y="458" font-size="11.5" fill="#94a3b8">4. 用户在外服主动点收藏 / 历史同步 →</text>
            <text x="310" y="476" font-size="11.5" font-weight="600" fill="#f3f6fb">   才将该单部作品收编进永久账本</text>
            <text x="310" y="498" font-size="11.5" fill="#94a3b8">5. 源池有片但基本盘无 → 仍是橙标</text>
            <text x="310" y="516" font-size="11.5" fill="#94a3b8">   详情另贴「源池有资源可播」不改色</text>
            <text x="310" y="536" font-size="11.5" fill="#34d399">✓ 杜绝 3 万+公服片灌爆个人库</text>
            <line x1="258" y1="260" x2="294" y2="390" stroke="#60a5fa" stroke-width="1.5" marker-end="url(#arr_in)" />

            <!-- 右侧：三条绝对隔离的处理流水线 -->
            <line x1="544" y1="110" x2="588" y2="95" stroke="#60a5fa" stroke-width="1.8" marker-end="url(#arr_in)" />
            <line x1="544" y1="185" x2="588" y2="295" stroke="#a78bfa" stroke-width="1.8" marker-end="url(#arr_in)" />
            <line x1="544" y1="275" x2="588" y2="480" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="4 3" marker-end="url(#arr_in)" />

            <!-- 分支 A: film 域 -->
            <rect x="590" y="10" width="380" height="190" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.6" />
            <text x="604" y="32" font-size="12.5" font-weight="600" fill="#60a5fa">分支 A · sync_domain = film（影视域）</text>
            <text x="604" y="54" font-size="11.5" fill="#f3f6fb">1. 多源去重：TMDB ＞ IMDb ＞ TVDB ＞ 豆瓣 ＞ 片名+年份</text>
            <text x="604" y="74" font-size="11.5" fill="#f3f6fb">2. 墓碑检查：命中墓碑或防复活指纹拦截（支持恢复/彻底清除）</text>
            <text x="604" y="94" font-size="11.5" font-weight="600" fill="#34d399">3. VL 自动归纳常规 vs 午夜（绝不按服/库名一刀切）</text>
            <text x="604" y="114" font-size="11.5" fill="#94a3b8">   • 单部人工锁最高优先；强/中信号 → /midnight</text>
            <text x="604" y="132" font-size="11.5" fill="#94a3b8">   • 弱信号 → pending 待审（只在午夜模式可见）</text>
            <text x="604" y="150" font-size="11.5" fill="#94a3b8">   • 无信号 → /regular（进模式 A 队列与智能分类库）</text>
            <text x="604" y="170" font-size="11.5" fill="#60a5fa">4. 允许按开关接入 Trakt 1–10 整分与历史双向回写</text>
            <text x="604" y="188" font-size="11.5" fill="#94a3b8">5. 豆瓣/IMDb/AI 片单自动入「我的片单」并算入 VL 总数</text>

            <!-- 分支 B: av 域 -->
            <rect x="590" y="214" width="380" height="198" rx="10" fill="#0d1320" stroke="#a78bfa" stroke-width="1.6" />
            <text x="604" y="236" font-size="12.5" font-weight="600" fill="#a78bfa">分支 B · sync_domain = av（AV 硬隔离域）</text>
            <text x="604" y="258" font-size="11.5" fill="#f3f6fb">1. 100% 跳过 TMDB 刮削、100% 永久禁止 Trakt</text>
            <text x="604" y="278" font-size="11.5" fill="#f3f6fb">2. AV 四轨身份解析（番号 / 里番 / 欧美 / 无番号指纹）</text>
            <text x="604" y="298" font-size="11.5" fill="#f3f6fb">3. 剥离 -C/-U/-UC 下沉版本层，work_id 一作一账</text>
            <text x="604" y="318" font-size="11.5" fill="#f3f6fb">4. 版本驱动分类：有码进有码、无码破解进无码破解</text>
            <text x="604" y="338" font-size="11.5" fill="#94a3b8">   • 碎片小视频按创作者/主播/目录聚合为合集卡</text>
            <text x="604" y="358" font-size="11.5" font-weight="600" fill="#a78bfa">5. 强制落 space = av → 仅经 /AV 独立凭据可见</text>
            <text x="604" y="378" font-size="11.5" fill="#94a3b8">6. 个人态纯本地 VL 同步，局域网 Outbox 对接AV 主库 AV</text>
            <text x="604" y="398" font-size="11.5" fill="#34d399">✓ 哪怕乱码无番号探花，也零概率漏进常规空间！</text>

            <!-- 分支 C: ignore 域 -->
            <rect x="590" y="426" width="380" height="124" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="604" y="450" font-size="12.5" font-weight="600" fill="#94a3b8">分支 C · sync_domain = ignore（忽略跳过）</text>
            <text x="604" y="474" font-size="11.5" fill="#94a3b8">• 直接跳过，不扫描、不建 Work、不计总数、不下发线路</text>
            <text x="604" y="496" font-size="11.5" fill="#94a3b8">• 适用于家庭录像、个人相册、音乐 MV、临时测试库</text>
            <text x="604" y="518" font-size="11.5" fill="#94a3b8">• 遵循只增不减铁律：切换 ignore 不物理删除历史账本</text>
          </svg></div><div class="guide-grid" style="margin-top:12px"><div class="g-box"><h4>播片线路停用与进度同步解耦（C10）</h4><p class="note">停用某外部 Emby 源或其全部播片子线路，仅停止播片选线；只要开启「进度同步」，仍自动回退 <code>base_url</code>/首线地址正常拉取收藏、历史与播放进度。</p></div><div class="g-box"><h4>外部 Porn 服自动建 AV 意向档（C12）</h4><p class="note">外部 AV 供源服仍绝不扫全库灌账；仅当用户在外部 Porn 服主动收藏/看过库外番号时，经 4 道守卫（非 0 字节空壳、有效规范番号、非墓碑/防复活指纹、零 TMDB/Trakt）自动建纯 AV <code>intent</code> 意向档并支持双向进度推送。</p></div></div>`},{id:"guide-03",title:"三、三条业务供应链全景与 VL 极简两轴边界（不管中间整理态）",html:`<div class="note">下载、转存、整理、基本盘落盘全由外部供应链（MP+TTD、AVDB+mdc-ng）内部闭环；VL 只管两件事：<b>① 资产轴（查 Emby 基本盘库里有没有）</b> × <b>② 订阅轴（联动 MP / AVDB 发起与同步订阅状态）</b>。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 410" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr2" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="190" y="6" width="166" height="398" rx="10" fill="none" stroke="#94a3b8" stroke-width="1.3" stroke-dasharray="6 4" />
            <text x="273" y="23" text-anchor="middle" font-size="11.5" font-weight="600" fill="#94a3b8">外部自闭环（VL 不管中间态）</text>

            <rect x="10" y="34" width="960" height="108" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.3" />
            <text x="24" y="55" font-size="12.5" font-weight="600" fill="#60a5fa">① 常规空间链（space = regular）</text>

            <rect x="24" y="68" width="145" height="60" rx="6" fill="#141c2c" stroke="#f472b6" stroke-width="1.4" />
            <text x="96" y="92" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">MoviePilot 订阅</text>
            <text x="96" y="112" text-anchor="middle" font-size="11.5" fill="#60a5fa">⇄ VL 发起/同步状态</text>

            <line x1="169" y1="98" x2="195" y2="98" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="198" y="68" width="150" height="60" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 3" />
            <text x="273" y="92" text-anchor="middle" font-size="11.5" font-weight="600" fill="#94a3b8">PT/TTD获取→整理</text>
            <text x="273" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">CD2/基本盘落盘刷新</text>

            <line x1="348" y1="98" x2="372" y2="98" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="374" y="68" width="160" height="60" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.4" />
            <text x="454" y="92" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">绿联追更基本盘</text>
            <text x="454" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">+ 影视基本盘 / 外服供源</text>

            <line x1="534" y1="98" x2="558" y2="98" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="560" y="68" width="212" height="60" rx="6" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="666" y="92" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">VL 记账映射（查库有无）</text>
            <text x="666" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">库里有=已入库 · 读空自动熔断</text>

            <line x1="772" y1="98" x2="796" y2="98" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="798" y="68" width="158" height="60" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.5" />
            <text x="877" y="92" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">Vidora /regular</text>
            <text x="877" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">常规凭据 · 零午夜/AV</text>

            <rect x="10" y="156" width="960" height="108" rx="10" fill="#0d1320" stroke="#f472b6" stroke-width="1.3" />
            <text x="24" y="177" font-size="12.5" font-weight="600" fill="#f472b6">② 午夜空间链（space = midnight · 共用 MP，不拆第二台 MP）</text>

            <rect x="24" y="190" width="145" height="60" rx="6" fill="#141c2c" stroke="#f472b6" stroke-width="1.4" />
            <text x="96" y="214" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">MP 订阅（午夜标）</text>
            <text x="96" y="234" text-anchor="middle" font-size="11.5" fill="#60a5fa">⇄ VL 发起/同步状态</text>

            <line x1="169" y1="220" x2="195" y2="220" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="198" y="190" width="150" height="60" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 3" />
            <text x="273" y="214" text-anchor="middle" font-size="11.5" font-weight="600" fill="#94a3b8">同链整理 + 23:00转移</text>
            <text x="273" y="234" text-anchor="middle" font-size="11.5" fill="#94a3b8">重命名落盘刷新</text>

            <line x1="348" y1="220" x2="372" y2="220" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="374" y="190" width="160" height="60" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.4" />
            <text x="454" y="214" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">同基本盘 Emby</text>
            <text x="454" y="234" text-anchor="middle" font-size="11.5" fill="#94a3b8">sync_domain = film</text>

            <line x1="534" y1="220" x2="558" y2="220" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="560" y="190" width="212" height="60" rx="6" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="666" y="214" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">查库有无 + 四级信号归类</text>
            <text x="666" y="234" text-anchor="middle" font-size="11.5" fill="#94a3b8">弱信号待审 · 人工锁最高</text>

            <line x1="772" y1="220" x2="796" y2="220" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="798" y="190" width="158" height="60" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.5" />
            <text x="877" y="214" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">Vidora /midnight</text>
            <text x="877" y="234" text-anchor="middle" font-size="11.5" fill="#94a3b8">午夜凭据 · 独立视图</text>

            <rect x="10" y="278" width="960" height="114" rx="10" fill="#0d1320" stroke="#a78bfa" stroke-width="1.3" />
            <text x="24" y="299" font-size="12.5" font-weight="600" fill="#a78bfa">③ AV 独立空间链（space = av · 永久禁 Trakt · 纯本地 VL 同步）</text>

            <rect x="24" y="312" width="145" height="64" rx="6" fill="#141c2c" stroke="#f5b942" stroke-width="1.4" />
            <text x="96" y="334" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">AVDB 订阅</text>
            <text x="96" y="352" text-anchor="middle" font-size="11.5" fill="#60a5fa">⇄ VL 发起/同步状态</text>
            <text x="96" y="368" text-anchor="middle" font-size="11.5" fill="#f5b942">失效显 source_error</text>

            <line x1="169" y1="344" x2="195" y2="344" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="198" y="312" width="150" height="64" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 3" />
            <text x="273" y="336" text-anchor="middle" font-size="11.5" font-weight="600" fill="#94a3b8">下载落盘→外部整理</text>
            <text x="273" y="356" text-anchor="middle" font-size="11.5" fill="#94a3b8">刮削命名进已整理</text>

            <line x1="348" y1="344" x2="372" y2="344" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="374" y="312" width="160" height="64" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.4" />
            <text x="454" y="334" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">AV 基本盘 + 索引</text>
            <text x="454" y="352" text-anchor="middle" font-size="11.5" fill="#94a3b8">库里有=已入库可播</text>
            <text x="454" y="368" text-anchor="middle" font-size="11.5" fill="#94a3b8">仅索引=VL未入库橙标</text>

            <line x1="534" y1="344" x2="558" y2="344" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="560" y="312" width="212" height="64" rx="6" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="666" y="334" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">AV 三层记账 + 四轨解析</text>
            <text x="666" y="352" text-anchor="middle" font-size="11.5" fill="#94a3b8">有码进有码 · 破解进破解</text>
            <text x="666" y="368" text-anchor="middle" font-size="11.5" fill="#94a3b8">中字/女优/片商/合集筛选</text>

            <line x1="772" y1="344" x2="796" y2="344" stroke="#94a3b8" stroke-width="1.5" marker-end="url(#arr2)" />
            <rect x="798" y="312" width="158" height="64" rx="6" fill="#141c2c" stroke="#34d399" stroke-width="1.5" />
            <text x="877" y="336" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">Vidora /AV</text>
            <text x="877" y="356" text-anchor="middle" font-size="11.5" fill="#94a3b8">AV 独立凭据 · 完全隔离</text>
          </svg></div>`},{id:"guide-04",title:"四、模式 A 行动队列生命周期 + 「百看不厌」与三空间绝对三轨隔离",html:`<div class="note">待观看是追片收件箱（常规库暂时隐藏，清一部少一部）；观看中常规库恢复可见（最高已看集+1、一剧一条）；百看不厌是已归档精品的私人殿堂快捷入口（常规库不隐藏，形态×情景双轴切片，绝对隔离午夜与 AV）。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 440" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_lc" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <!-- 上轨：常规主链路（模式 A） -->
            <rect x="10" y="10" width="960" height="205" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.4" />
            <text x="24" y="32" font-size="12.5" font-weight="600" fill="#60a5fa">上轨 · 常规空间（/regular）模式 A 动态流转（行动队列有进有出）</text>

            <rect x="22" y="54" width="142" height="106" rx="8" fill="#141c2c" stroke="#60a5fa" />
            <text x="93" y="78" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">任意入口建意向</text>
            <text x="93" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">外服影视红心（想看）</text>
            <text x="93" y="116" text-anchor="middle" font-size="11.5" fill="#94a3b8">订阅 / Trakt 想看</text>
            <text x="93" y="134" text-anchor="middle" font-size="11.5" fill="#94a3b8">豆瓣导入 / 手动追踪</text>
            <text x="93" y="152" text-anchor="middle" font-size="11.5" fill="#60a5fa">（未开看状态）</text>

            <line x1="164" y1="107" x2="190" y2="107" stroke="#60a5fa" stroke-width="1.7" marker-end="url(#arr_lc)" />

            <rect x="192" y="46" width="174" height="122" rx="8" fill="#141c2c" stroke="#60a5fa" stroke-width="1.6" />
            <text x="279" y="68" text-anchor="middle" font-size="12.5" font-weight="600" fill="#60a5fa">第 1 位：待观看</text>
            <text x="279" y="88" text-anchor="middle" font-size="11.5" fill="#f3f6fb">专注追片收件箱</text>
            <text x="279" y="106" text-anchor="middle" font-size="11.5" fill="#94a3b8">常规分类库中暂时隐藏</text>
            <text x="279" y="124" text-anchor="middle" font-size="11.5" fill="#94a3b8">清一部少一部不重复占位</text>
            <text x="279" y="142" text-anchor="middle" font-size="11.5" fill="#94a3b8">TMDB 匹配源池有无资源</text>
            <text x="279" y="160" text-anchor="middle" font-size="11.5" fill="#f472b6">左上例外：电影贴紫标</text>

            <line x1="366" y1="107" x2="394" y2="107" stroke="#60a5fa" stroke-width="1.7" marker-end="url(#arr_lc)" />
            <text x="380" y="96" text-anchor="middle" font-size="11" fill="#f3f6fb">开看</text>

            <rect x="396" y="46" width="156" height="122" rx="8" fill="#141c2c" stroke="#f5b942" stroke-width="1.5" />
            <text x="474" y="68" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f5b942">观看中</text>
            <text x="474" y="88" text-anchor="middle" font-size="11.5" fill="#f3f6fb">常规分类库恢复可见</text>
            <text x="474" y="106" text-anchor="middle" font-size="11.5" fill="#94a3b8">剧集下一集自动推进：</text>
            <text x="474" y="124" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">最高已看集 + 1</text>
            <text x="474" y="142" text-anchor="middle" font-size="11.5" fill="#34d399">V3 写时投影严格一剧一条</text>
            <text x="474" y="160" text-anchor="middle" font-size="11.5" fill="#94a3b8">（告别同剧散落多条）</text>

            <line x1="552" y1="107" x2="588" y2="107" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_lc)" />
            <text x="570" y="96" text-anchor="middle" font-size="11" fill="#34d399">≥90%</text>

            <rect x="590" y="46" width="166" height="122" rx="8" fill="#141c2c" stroke="#34d399" stroke-width="1.5" />
            <text x="673" y="68" text-anchor="middle" font-size="12.5" font-weight="600" fill="#34d399">智能分类媒体库</text>
            <text x="673" y="88" text-anchor="middle" font-size="11.5" fill="#f3f6fb">华语/日韩/欧美/国漫…</text>
            <text x="673" y="106" text-anchor="middle" font-size="11.5" fill="#94a3b8">自动移出「待观看」</text>
            <text x="673" y="124" text-anchor="middle" font-size="11.5" fill="#94a3b8">想看自动清·真收藏保留</text>
            <text x="673" y="142" text-anchor="middle" font-size="11.5" fill="#94a3b8">入时间线·支持置顶📌</text>
            <text x="673" y="160" text-anchor="middle" font-size="11.5" fill="#94a3b8">累计重刷次·左上贴绿勾</text>

            <line x1="756" y1="84" x2="786" y2="74" stroke="#f5b942" stroke-width="1.7" marker-end="url(#arr_lc)" />
            <rect x="788" y="24" width="170" height="96" rx="8" fill="#141c2c" stroke="#f5b942" stroke-width="1.6" />
            <text x="873" y="45" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f5b942">第 2 位：百看不厌</text>
            <text x="873" y="64" text-anchor="middle" font-size="11.5" fill="#f3f6fb">9 分及以上 或 标「重刷」</text>
            <text x="873" y="81" text-anchor="middle" font-size="11.5" fill="#94a3b8">形态×情景双轴切片·抽片</text>
            <text x="873" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">常规库不隐藏（双入口）</text>
            <text x="873" y="113" text-anchor="middle" font-size="11.5" fill="#f5b942">绝对隔离午夜与 AV</text>

            <line x1="756" y1="138" x2="786" y2="156" stroke="#f87171" stroke-width="1.6" marker-end="url(#arr_lc)" />
            <rect x="788" y="128" width="170" height="74" rx="8" fill="#141c2c" stroke="#f87171" />
            <text x="873" y="150" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f87171">三级墓碑回收站</text>
            <text x="873" y="168" text-anchor="middle" font-size="11.5" fill="#94a3b8">仅手动删除进入，同步永</text>
            <text x="873" y="185" text-anchor="middle" font-size="11.5" fill="#94a3b8">不回流 · 支持一键恢复</text>

            <!-- 中轨：午夜私密隔离专线 -->
            <rect x="10" y="228" width="960" height="94" rx="10" fill="#0d1320" stroke="#f472b6" stroke-width="1.5" stroke-dasharray="5 4" />
            <text x="24" y="250" font-size="12.5" font-weight="600" fill="#f472b6">中轨 · 午夜剧场独立专轨（/midnight · 独立 ServerId 与凭据，彻底隔离常规与百看不厌）</text>
            <text x="24" y="272" font-size="11.5" fill="#f3f6fb">• 独立待观看 / 观看中 / 观看历史 / 评分视图，绝不混入常规首页精选或「百看不厌」殿堂</text>
            <text x="24" y="292" font-size="11.5" fill="#94a3b8">• 内部闭环：艺术情色 / 感官三级两档 + 地区/年代/画质多维筛选与置顶</text>
            <text x="24" y="311" font-size="11.5" fill="#34d399">• V3 升级：客厅设备仅配置 /regular 凭据即可天然零露出，不再依赖旧版易越权的“客厅模式开关”</text>

            <!-- 下轨：AV 独立专轨 -->
            <rect x="10" y="334" width="960" height="94" rx="10" fill="#0d1320" stroke="#a78bfa" stroke-width="1.5" stroke-dasharray="5 4" />
            <text x="24" y="356" font-size="12.5" font-weight="600" fill="#a78bfa">下轨 · AV 独立专轨（/AV · 独立 ServerId 与凭据，永久禁 Trakt，纯本地 VL 跨端闭环）</text>
            <text x="24" y="378" font-size="11.5" fill="#f3f6fb">• 按版本驱动分类（有码进有码、无码破解进无码破解）+ 中字/女优/片商/私拍创作者合集</text>
            <text x="24" y="398" font-size="11.5" fill="#94a3b8">• 独立收藏/想看/评分/重刷/历史/置顶，全部留在本地 VL 数据库；与常规/午夜零串库、零计数污染</text>
            <text x="24" y="417" font-size="11.5" fill="#f5b942">• AV 仅意向作品（橙标）与 AV 基本盘可播作品分显计数，不把未入库索引伪装为可播片源</text>
          </svg></div><div class="rule-box" style="margin-top:12px"><h4>收藏分层契约（C7 定稿 · 方式 1）</h4><p class="note"><b>真收藏（<code>loved</code>，看完永不自动消退）</b>：VL Web 端、VL 映射三个虚拟服（<code>/regular</code> <code>/midnight</code> <code>/AV</code>，含库外人物作品）、评分 ≥ 8 分、以及 AV 域双服（<code>🔞Porn</code>、<code>Porn服（直连）</code>）同步收藏。<br/><b>想看（<code>want</code>，进待观看队列，不污染精选收藏）</b>：仅 7 台外部影视 Emby 服同步拉入的历史红心。</p></div>`},{id:"guide-05",title:"五、午夜剧场四级信号归类流程、存量保护与内部两档质感分级",html:`<div class="note">核心原则：<b>不按服一刀切</b>；两轴独立（<code>classification_state</code> + <code>review_status</code>）；强/中信号进午夜（港产三级双命中），弱信号（如《灵笼》单裸 III）进待审核仅午夜可见，无信号与 <code>CA-18+</code> 进常规；内部按地区序与「艺术情色（≥100 票高分/《情色高分》/个评≥8/手动锁）vs 感官三级」两档组织。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 230" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_mid" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="10" y="16" width="200" height="118" rx="8" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="24" y="40" font-size="12.5" font-weight="600" fill="#f3f6fb">① 收集多维证据</text>
            <text x="24" y="62" font-size="11.5" fill="#94a3b8">• 体裁（Genres）与标签</text>
            <text x="24" y="80" font-size="11.5" fill="#94a3b8">• 官方分级（排除 CA-18+）</text>
            <text x="24" y="98" font-size="11.5" fill="#94a3b8">• 源库名 / 服名 / 策展标记</text>
            <text x="24" y="118" font-size="11.5" fill="#60a5fa">证据全存 classification_evidence</text>

            <line x1="210" y1="75" x2="244" y2="75" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_mid)" />

            <rect x="246" y="16" width="215" height="118" rx="8" fill="#0d1320" stroke="#f87171" stroke-width="1.5" />
            <text x="260" y="40" font-size="12.5" font-weight="600" fill="#f87171">② 先查手动锁优先序</text>
            <text x="260" y="62" font-size="11.5" font-weight="600" fill="#f3f6fb">1. 单部手动锁（最高，永不覆盖）</text>
            <text x="260" y="82" font-size="11.5" fill="#94a3b8">2. 批量手动锁 / 自动锁</text>
            <text x="260" y="98" font-size="11.5" fill="#94a3b8">   （可被强/中信号纠正）</text>
            <text x="260" y="118" font-size="11.5" fill="#94a3b8">3. 系统自动判定（记建议）</text>

            <line x1="461" y1="75" x2="495" y2="75" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_mid)" />

            <rect x="497" y="16" width="225" height="118" rx="8" fill="#0d1320" stroke="#f472b6" stroke-width="1.5" />
            <text x="511" y="40" font-size="12.5" font-weight="600" fill="#f472b6">③ 四级信号与存量保护</text>
            <text x="511" y="62" font-size="11.5" fill="#f3f6fb">• 强/中信号 → midnight / confirmed</text>
            <text x="511" y="80" font-size="11.5" fill="#f5b942">• 仅弱信号 → normal / pending 待审</text>
            <text x="511" y="98" font-size="11.5" fill="#34d399">• 无信号 → normal / confirmed</text>
            <text x="511" y="118" font-size="11.5" fill="#94a3b8">已确认午夜防弱信号翻转洪水</text>

            <line x1="722" y1="75" x2="756" y2="75" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_mid)" />

            <rect x="758" y="16" width="212" height="118" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.5" />
            <text x="772" y="40" font-size="12.5" font-weight="600" fill="#34d399">④ 落位与午夜内部分级</text>
            <text x="772" y="62" font-size="11.5" fill="#f3f6fb">• 午夜与待审仅在 /midnight 露出</text>
            <text x="772" y="80" font-size="11.5" fill="#94a3b8">• 待审默认平铺、无数据时隐藏</text>
            <text x="772" y="98" font-size="11.5" fill="#f472b6">• 两档：艺术情色 vs 感官三级</text>
            <text x="772" y="118" font-size="11.5" fill="#94a3b8">• 常规 /regular 绝对零露出</text>

            <!-- 底部条：午夜内部地区序与两档判定 -->
            <rect x="10" y="150" width="960" height="70" rx="8" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="24" y="174" font-size="11.5" font-weight="600" fill="#f472b6">午夜内部二次组织（只影响午夜内位置，不改变是否进午夜）</text>
            <text x="24" y="195" font-size="11.5" fill="#f3f6fb">• 艺术情色：≥100 票高分 /《情色高分》片单 / 个人评分 ≥8 / 手动锁；其余归「感官三级」一键互切</text>
            <text x="24" y="212" font-size="11.5" fill="#94a3b8">• 地区：大陆 / 港台 / 韩国 / 日本 / 欧美 / 东南亚 / 其他 · 支持质感分级与多维筛选/ 常看(≥2次) / 随机抽一部</text>
          </svg></div><div class="rule-box" style="margin-top:12px"><h4>待审核（<code>pending</code>）全链路硬隔离（C1）</h4><p class="note">常规、午夜与 AV 空间的 <code>review_status = pending</code> 作品一律仅留审核队列，严禁透出至虚拟服主库、分类计数、Latest、大海报、Resume/NextUp 与搜索（仅管理员从审核队列点入详情/试播时定向放行）。</p></div>`},{id:"guide-06",title:"六、AV 独立域全流水线：跨服统一 ID × 8 步分类漏斗 × 可插拔高清海报 × 纯本地同步",html:`<div class="note">V3.5 正式定型：<b>VL 拥有独立作品身份（<code>av_work_identifiers</code> 跨多服聚合归并）</b>，不依赖 Emby ItemId；接入自动过滤 Emby 空壳合集（BoxSet/Folder），经 <b>8 步分类漏斗</b>（6 大一级 20 精细二级·含成人短剧 + 地域防串门禁）精准归类、女优主次排位（主演在前·番号在后）；海报走 <b>可插拔多级高清链</b>（本机 AVDB R18/JavDB 优先 → AV Emby 多源 900px/1920px 原生兜底 → 人工上传锁），落盘至独立物理目录 <code>POSTER_DIR/av/</code>；代码层永久硬禁 TMDB 与 Trakt。</div>
        <div class="vision-grid" style="margin-top:10px">
          <div class="v-card"><div class="v-num">STEP 1 · 跨服统一身份</div><h3><code>av_work_identifiers</code> 多别名账本</h3><p>规范番号、JavDB/DMM ID、文件名指纹、多服 Emby <code>source_item_id</code> 统一映射到唯一永久 <code>work_id</code>；同一部片同时在多台 AV 服时自动聚合并保留全部可播版本（有码 / 无码流出 / 无码破解独立共存）。</p></div>
          <div class="v-card"><div class="v-num">STEP 2 · 8 步分类漏斗</div><h3>6 大一级 × 20 精细二级（含成人短剧）+ 过滤空壳</h3><p>先剔除 0 字节 Emby BoxSet 空壳，再按「人工锁 → 动漫/VR → 主播直播 → 国产/欧美地域门禁 → FC2/无码流出/破解/原生无码 → 日系素人/有码」严格漏斗归类，彻底杜绝国产/欧美串入日系无码。</p></div>
          <div class="v-card"><div class="v-num">STEP 3 · 零硬依赖高清海报</div><h3>AVDB 优先 → AV Emby 多源无缝兜底</h3><p>已装 AVDB 时优先拉取 R18 / JavDB 高清图与女优头像；未装 AVDB、网络离线或国产/自拍未收录时自动 5 分钟熔断并无缝切换至 AV 基本盘与供源池 Emby 原生高清图（900px / 1920px）。</p></div>
          <div class="v-card"><div class="v-num">STEP 4 · 纯本地隐私闭环</div><h3>物理目录隔离 + 零外发</h3><p>海报独立落盘 <code>POSTER_DIR/av/</code>，图片通道（含 <code>raw=1</code>）强制校验 AV 权限；观看进度、收藏、1–10 评分、百看不厌与自定义标签纯本地跨端同步，绝不触碰 TMDB / Trakt。</p></div>
        </div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 560" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_av" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="10" y="10" width="218" height="390" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="22" y="32" font-size="12.5" font-weight="600" fill="#f3f6fb">① AV 域原始输入样例</text>

            <rect x="20" y="46" width="198" height="72" rx="6" fill="#141c2c" stroke="#60a5fa" />
            <text x="30" y="65" font-size="11.5" font-weight="600" fill="#60a5fa">商业/素人/FC2/国产厂牌</text>
            <text x="30" y="83" font-size="11.5" fill="#94a3b8">SSIS-123-UC.mp4 / -C.mp4</text>
            <text x="30" y="100" font-size="11.5" fill="#94a3b8">FC2-PPV-1234567 · MD-0123</text>
            <text x="30" y="114" font-size="11.5" fill="#94a3b8">200GANA-3463 · CARIB_...</text>

            <rect x="20" y="128" width="198" height="62" rx="6" fill="#141c2c" stroke="#f472b6" />
            <text x="30" y="148" font-size="11.5" font-weight="600" fill="#f472b6">里番 / 连载成人短剧</text>
            <text x="30" y="166" font-size="11.5" fill="#94a3b8">某系列 OVA 第1集 / 第2集</text>
            <text x="30" y="182" font-size="11.5" fill="#94a3b8">带制作社 / Bangumi / 系列号</text>

            <rect x="20" y="200" width="198" height="62" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="30" y="220" font-size="11.5" font-weight="600" fill="#f5b942">欧美商业场景</text>
            <text x="30" y="238" font-size="11.5" fill="#94a3b8">Blacked.2025.08.12.Title.mp4</text>
            <text x="30" y="254" font-size="11.5" fill="#94a3b8">无日系番号，带厂牌/日期/演员</text>

            <rect x="20" y="272" width="198" height="116" rx="6" fill="#141c2c" stroke="#a78bfa" />
            <text x="30" y="292" font-size="11.5" font-weight="600" fill="#a78bfa">无番号资产与碎片小视频</text>
            <text x="30" y="310" font-size="11.5" fill="#94a3b8">• 探花 / 无编号国产</text>
            <text x="30" y="328" font-size="11.5" fill="#94a3b8">• 主播录屏 / 韩国女主播</text>
            <text x="30" y="346" font-size="11.5" fill="#94a3b8">• 几十秒~几分钟私拍小视频</text>
            <text x="30" y="364" font-size="11.5" fill="#94a3b8">• 标题含广告域名/emoji噪音</text>

            <line x1="228" y1="82" x2="256" y2="82" stroke="#60a5fa" stroke-width="1.6" marker-end="url(#arr_av)" />
            <line x1="228" y1="159" x2="256" y2="159" stroke="#f472b6" stroke-width="1.6" marker-end="url(#arr_av)" />
            <line x1="228" y1="231" x2="256" y2="231" stroke="#f5b942" stroke-width="1.6" marker-end="url(#arr_av)" />
            <line x1="228" y1="330" x2="256" y2="330" stroke="#a78bfa" stroke-width="1.6" marker-end="url(#arr_av)" />

            <rect x="259" y="10" width="275" height="390" rx="10" fill="#0d1320" stroke="#60a5fa" stroke-width="1.5" />
            <text x="271" y="32" font-size="12.5" font-weight="600" fill="#60a5fa">② 四轨身份解析器（Identity）</text>

            <rect x="270" y="46" width="253" height="72" rx="6" fill="#141c2c" stroke="#60a5fa" />
            <text x="280" y="65" font-size="11.5" font-weight="600" fill="#f3f6fb">轨 1 · 严格番号轨（前缀白名单）</text>
            <text x="280" y="83" font-size="11.5" fill="#94a3b8">剥离 -C / -U / -UC / -CD1 下沉版本层</text>
            <text x="280" y="100" font-size="11.5" fill="#f3f6fb">例：SSIS-123-UC → 主码 SSIS-123</text>
            <text x="280" y="114" font-size="11.5" fill="#94a3b8">FC2 归一 FC2-PPV-数字；异常进待审</text>

            <rect x="270" y="128" width="253" height="62" rx="6" fill="#141c2c" stroke="#f472b6" />
            <text x="280" y="148" font-size="11.5" font-weight="600" fill="#f3f6fb">轨 2 · 番组剧集轨（is_episodic=true）</text>
            <text x="280" y="166" font-size="11.5" fill="#94a3b8">锚点：系列主档 work_id + episodes 集号</text>
            <text x="280" y="182" font-size="11.5" fill="#94a3b8">6 集 OVA 收成 1 张系列卡，保留逐集进度</text>

            <rect x="270" y="200" width="253" height="62" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="280" y="220" font-size="11.5" font-weight="600" fill="#f3f6fb">轨 3 · 欧美场景轨（禁跑日系正则）</text>
            <text x="280" y="238" font-size="11.5" fill="#94a3b8">锚点：厂牌 + 日期 + 规范场景名 / NFO ID</text>
            <text x="280" y="254" font-size="11.5" fill="#94a3b8">缺元数据时自动降级走轨 4 指纹</text>

            <rect x="270" y="272" width="253" height="116" rx="6" fill="#141c2c" stroke="#a78bfa" />
            <text x="280" y="292" font-size="11.5" font-weight="600" fill="#f3f6fb">轨 4 · 无番号指纹与合集轨</text>
            <text x="280" y="310" font-size="11.5" fill="#94a3b8">① AV 主库 gcid 优先（100% 精准去重）</text>
            <text x="280" y="328" font-size="11.5" fill="#94a3b8">② size + 时长(±2s) + 去噪标题哈希</text>
            <text x="280" y="346" font-size="11.5" fill="#94a3b8">③ 兜底 source_id+item_id（禁按标题盲合）</text>
            <text x="280" y="366" font-size="11.5" font-weight="600" fill="#34d399">★ 碎片小视频按创作者/主播/目录聚合合集卡</text>

            <line x1="534" y1="205" x2="564" y2="205" stroke="#94a3b8" stroke-width="1.8" marker-end="url(#arr_av)" />

            <rect x="567" y="10" width="403" height="390" rx="10" fill="#0d1320" stroke="#34d399" stroke-width="1.5" />
            <text x="580" y="32" font-size="12.5" font-weight="600" fill="#34d399">③ 三层记账 × 版本驱动分类（总账不分裂）</text>

            <rect x="579" y="46" width="379" height="86" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="590" y="65" font-size="11.5" font-weight="600" fill="#f3f6fb">第 1 层 · Work 主账本（1 部作品 = 1 个 work_id）</text>
            <text x="590" y="83" font-size="11.5" fill="#94a3b8">• 收藏 / 想看 / 评分 / 已看 / 进度全局唯一，不因多版分裂</text>
            <text x="590" y="101" font-size="11.5" fill="#94a3b8">• AV 总数 KPI 按唯一 work_id 去重；账本数与可播数分显</text>
            <text x="590" y="119" font-size="11.5" fill="#94a3b8">• 挂 av_work_meta（番号/女优/片商/系列/发行日）</text>

            <rect x="579" y="142" width="379" height="106" rx="6" fill="#141c2c" stroke="#60a5fa" />
            <text x="590" y="161" font-size="11.5" font-weight="600" fill="#60a5fa">第 2 层 · Version 版本属性（逐条精确打标）</text>
            <text x="590" y="179" font-size="11.5" fill="#f3f6fb">• censor_edition：有码 / 无码破解 / 无码流出 / 原生无码</text>
            <text x="590" y="197" font-size="11.5" fill="#f3f6fb">• zh_sub_type：内嵌中字 / 外挂中字 / AI 中字 / 无字幕</text>
            <text x="590" y="215" font-size="11.5" fill="#94a3b8">• 判定依据：文件名(-C/-UC)+Emby字幕轨(chi)+MDC标签</text>
            <text x="590" y="233" font-size="11.5" fill="#94a3b8">• Vidora 选线展示：AV 基本盘 · 无码破解 · 中字 · 1080P · 6.2GB</text>

            <rect x="579" y="258" width="379" height="130" rx="6" fill="#141c2c" stroke="#a78bfa" stroke-width="1.5" />
            <text x="590" y="278" font-size="11.5" font-weight="600" fill="#a78bfa">第 3 层 · 分类输出：有码进有码，无码破解进无码破解</text>
            <text x="590" y="298" font-size="11.5" fill="#f3f6fb">• 仅有码版本 → 只出现在「有码」虚拟库</text>
            <text x="590" y="316" font-size="11.5" fill="#f3f6fb">• 仅破解版本 → 只出现在「无码破解」虚拟库</text>
            <text x="590" y="334" font-size="11.5" fill="#f3f6fb">• 同号并存两版 → 分别进两库并默认路由对应线路（总数仍=1）</text>
            <text x="590" y="352" font-size="11.5" fill="#94a3b8">  （预留可选开关：洗版得破解后自动从「有码」隐藏）</text>
            <text x="590" y="372" font-size="11.5" fill="#94a3b8">• 正交叠加维度：中文字幕 / 女优 / 片商 / 时长分档(&lt;10分/长片)</text>

            <rect x="10" y="414" width="960" height="134" rx="10" fill="#0d1320" stroke="#f87171" stroke-width="1.5" />
            <text x="24" y="438" font-size="12.5" font-weight="600" fill="#f87171">④ AV 个人数据与同步硬边界（代码层永久硬禁 Trakt · 纯本地私有云闭环）</text>

            <rect x="24" y="452" width="295" height="82" rx="6" fill="#141c2c" stroke="#f87171" />
            <text x="36" y="472" font-size="11.5" font-weight="600" fill="#f87171">Trakt 适配器：Space.AV 永久拒绝</text>
            <text x="36" y="490" font-size="11.5" fill="#94a3b8">• TRAKT_ALLOWED_SPACES = {regular, midnight}</text>
            <text x="36" y="508" font-size="11.5" fill="#94a3b8">• 零报错、不占 998 配额、零隐私外泄</text>
            <text x="36" y="524" font-size="11.5" fill="#34d399">✓ M0 门禁测试已强制锁定</text>

            <rect x="335" y="452" width="305" height="82" rx="6" fill="#141c2c" stroke="#34d399" />
            <text x="347" y="472" font-size="11.5" font-weight="600" fill="#34d399">多设备跨端同步：经本地 VL /AV 闭环</text>
            <text x="347" y="490" font-size="11.5" fill="#94a3b8">• 唯一真相源 = 本地 NAS 的 VL 数据库</text>
            <text x="347" y="508" font-size="11.5" fill="#94a3b8">• 手机/iPad/TV 的 Vidora 连 /AV 即实时同步</text>
            <text x="347" y="524" font-size="11.5" fill="#94a3b8">• 仅与局域网AV 主库 Emby 跑 Outbox 进度回读</text>

            <rect x="656" y="452" width="300" height="82" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="668" y="472" font-size="11.5" font-weight="600" fill="#f5b942">外部 AV 供源 &amp; 备份隐私分区</text>
            <text x="668" y="490" font-size="11.5" fill="#94a3b8">• 外部 Porn 服不扫全库；收藏/已看经4守卫建 AV intent</text>
            <text x="668" y="508" font-size="11.5" fill="#94a3b8">• 全量 JSONL 带 space=av 逻辑分区</text>
            <text x="668" y="524" font-size="11.5" fill="#94a3b8">• 传云端 WebDAV 时可选 AV 仅留本地或加密</text>
          </svg></div><div class="guide-grid" style="margin-top:12px"><div class="g-box"><h4>AV 精准番号聚合 · 无码纯净过滤 · 首页净化（C13/C14/C16）</h4><ul><li><b>精准聚合</b>：仅按规范番号精确跨服聚合线路（绝不按片名模糊拼装），详情与 <code>PlaybackInfo</code> 统一最多输出 8 条；</li><li><b>无码单向纯净过滤</b>：原生无码/无码破解/无码流出作品默认优先仅展示无码线路，全无无码时自动回退有码并明确提示；</li><li><b>空壳与计数对齐</b>：0 字节无视频后缀目录/合集壳强制剥离误刮 TMDB/IMDb 并入空壳墓碑；AV 分类查询与侧边栏计数严格排除活跃墓碑与 <code>pending</code>；首页大海报与 <code>Latest</code> 仅展示活跃可播正片。</li></ul></div><div class="g-box"><h4>AVDB 代理隔离、45s 熔断与演员库外双源融合（C20/C23）</h4><ul><li><b>局域网直连防代理干扰</b>：<code>AvdbClient</code> 全部请求强制 <code>trust_env=False</code>，所有高频外调入口统一接入 45s 故障熔断；</li><li><b>女优库外双源兜底</b>：优先拉取本机 AVDB/JavDB 全网作品；当未装 AVDB、AVDB 503 异常或返回 0 条库外时，自动无缝降级至已启用 AV 供源服标准 <code>/emby/Persons</code> → <code>PersonIds</code> 拉取库外作品，并经 <code>/api/v1/persons/provider-image</code> 与播放器代理缓存封面。</li></ul></div></div>`},{id:"guide-07",title:"七、Web 端全部玩法如何 1:1 映射进 Vidora（精细主库 / 智能片单 / 评分中心）",html:`<div class="note">默认精细主库（可一键切精简 8 大类）、平铺↔合集双形态切换、子片单拖拽调序、任意片单一键升主；智能片单工作台（8 场景模板 + 18 参数编辑器 + 港台/4K·杜比HDR·待洗版切片）；评分中心（1–10 整分、极速补打分、反差榜）；详情 Taglines 直显「★ 我的评分 / 已刷 N 次」与「【我的短评】」。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 370" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_map" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#34d399" />
              </marker>
            </defs>

            <!-- 左列：Web 端配置与玩法 -->
            <rect x="10" y="10" width="415" height="62" rx="8" fill="#0d1320" stroke="#60a5fa" stroke-width="1.4" />
            <text x="24" y="33" font-size="12.5" font-weight="600" fill="#f3f6fb">1. 精细主库 × 双形态编排 × 一键升主（按空间独立配置）</text>
            <text x="24" y="52" font-size="11.5" fill="#94a3b8">精细主库 ↔ 精简 8 大类 · 平铺 ↔ 合集双形态 · 拖拽调序 · 任意片单升主映射</text>

            <rect x="10" y="82" width="415" height="62" rx="8" fill="#0d1320" stroke="#f5b942" stroke-width="1.4" />
            <text x="24" y="105" font-size="12.5" font-weight="600" fill="#f5b942">2. 智能片单工作台（8 场景模板 + 18 项全参数引擎）</text>
            <text x="24" y="124" font-size="11.5" fill="#94a3b8">港台 × 年代 × 高分 × 画质(4K/杜比HDR/待洗版) 多维切片</text>

            <rect x="10" y="154" width="415" height="62" rx="8" fill="#0d1320" stroke="#f5b942" stroke-width="1.4" />
            <text x="24" y="177" font-size="12.5" font-weight="600" fill="#f5b942">3. 评分中心（1–10 整分）+ 百看不厌情景短签</text>
            <text x="24" y="196" font-size="11.5" fill="#94a3b8">极速补打分 / 交互柱图 / 锚点反差榜 / ≥9分自动进百看不厌</text>

            <rect x="10" y="226" width="415" height="62" rx="8" fill="#0d1320" stroke="#f472b6" stroke-width="1.4" />
            <text x="24" y="249" font-size="12.5" font-weight="600" fill="#f472b6">4. 单片置顶 📌 + 一句话短评 + 累计重刷次数</text>
            <text x="24" y="268" font-size="11.5" fill="#94a3b8">常规、午夜、AV 均各自独立支持单库置顶与观看频次累计</text>

            <rect x="10" y="298" width="415" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="24" y="321" font-size="12.5" font-weight="600" fill="#34d399">5. 我的片单 / 豆瓣 / IMDb / Trakt / AI 导入</text>
            <text x="24" y="340" font-size="11.5" fill="#94a3b8">「我的片单」含智能与手动片单，可设归属同步在其他合集显示 + 离线海报</text>

            <!-- 箭头 -->
            <line x1="425" y1="41" x2="482" y2="41" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_map)" />
            <line x1="425" y1="113" x2="482" y2="113" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_map)" />
            <line x1="425" y1="185" x2="482" y2="185" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_map)" />
            <line x1="425" y1="257" x2="482" y2="257" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_map)" />
            <line x1="425" y1="329" x2="482" y2="329" stroke="#34d399" stroke-width="1.7" marker-end="url(#arr_map)" />

            <!-- 右列：Vidora 播放器原生呈现 -->
            <rect x="485" y="10" width="485" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="500" y="33" font-size="12.5" font-weight="600" fill="#34d399">Vidora 首页媒体库（/{mode}/Users/{uid}/Views）</text>
            <text x="500" y="52" font-size="11.5" fill="#94a3b8">精确按三空间各自设定的顺序与形态渲染；隐藏的库彻底不出、不串空间</text>

            <rect x="485" y="82" width="485" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="500" y="105" font-size="12.5" font-weight="600" fill="#f5b942">动态智能合集 / 一键升主首页独立入口</text>
            <text x="500" y="124" font-size="11.5" fill="#94a3b8">命中规则实时刷新；可停在「我的片单」或直接升格为 Vidora 首页顶层库</text>

            <rect x="485" y="154" width="485" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="500" y="177" font-size="12.5" font-weight="600" fill="#f5b942">独立「百看不厌」库 + 自动生成情景 BoxSet / 播放列表</text>
            <text x="500" y="196" font-size="11.5" fill="#94a3b8">常规 1–10 整分静默双向回写 Trakt；AV 1–10 整分纯本地同步不外发</text>

            <rect x="485" y="226" width="485" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="500" y="249" font-size="12.5" font-weight="600" fill="#f472b6">列表自动置顶浮出 + 详情页原生直显个人印记</text>
            <text x="500" y="268" font-size="11.5" fill="#94a3b8">Taglines 直显「★ 我的评分 10 · 已刷 3 次」，简介顶部直显「【我的短评】」</text>

            <rect x="485" y="298" width="485" height="62" rx="8" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="500" y="321" font-size="12.5" font-weight="600" fill="#60a5fa">「我的片单」合集库 + 跨服聚合选线秒播</text>
            <text x="500" y="340" font-size="11.5" fill="#94a3b8">按 TMDB/IMDb/番号 自动聚合基本盘与供源池可用线路，直选线路秒播</text>
          </svg></div><div class="guide-grid" style="margin-top:12px"><div class="g-box"><h4>播放器演员库内外全集与分栏排序（C20）</h4><p class="note">播放器点击任意演员/女优同时展示「库内已有 + 库外未入库」全部作品（影视接 TMDB，AV 走 AVDB/AV 供源服双源兜底）；兼容 <code>PersonIds</code> / <code>ArtistIds</code> / <code>Person</code> 与顶层大类/AV 组 <code>ParentId</code>，库外条目按 <code>IncludeItemTypes</code> 严格分栏（电影/剧集不串行），升序排序无年份置尾；点红心即登记意向并记为真收藏（AV 自动触发 AVDB 订阅）。</p></div><div class="g-box"><h4>命名实体容器过滤与多用户 10 分殿堂（C8/C21）</h4><p class="note"><code>/Genres</code>、<code>/Years</code>、<code>/Studios</code>、<code>/Tags</code> 与 <code>/Items/Filters</code> 支持全部容器类型 <code>ParentId</code>（<code>fine_*</code> / <code>top_*</code> / <code>av_grp_*</code> / <code>av_cat_*</code> / <code>col_*</code>）二次过滤；「10 分殿堂」智能合集已接入多用户个人评分 overlay，互不串分。</p></div></div>`},{id:"guide-08",title:"八、三空间硬隔离、分空间独立加锁、自定义隐蔽路径与单一守门员 7 步防线",html:`<div class="note"><code>/full</code> 全库入口已删除（一律 <code>404</code>），无前缀直连统一 <code>410</code>；三个独立 <code>ServerId</code>、单标量 <code>mode_scope</code> 绑定、支持分空间独立登录别名 <code>login_alias</code> 与独立锁密码 <code>space_password_hash</code>（改午夜/AV 锁仅踢本空间，不影响客厅常规服）；改路径跨空间穿透与跨空间字幕/图片直访一律 <code>404</code>。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 370" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr3" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="12" y="14" width="245" height="340" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="26" y="36" font-size="11.5" font-weight="600" fill="#94a3b8">入口与物理分表凭据（0004 已建）</text>

            <rect x="26" y="50" width="217" height="58" rx="6" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="134" y="72" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">/regular 请求</text>
            <text x="134" y="92" text-anchor="middle" font-size="11.5" fill="#94a3b8">mode_scope = regular</text>

            <rect x="26" y="120" width="217" height="58" rx="6" fill="#141c2c" stroke="#f472b6" stroke-width="1.5" />
            <text x="134" y="142" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">/midnight 请求</text>
            <text x="134" y="162" text-anchor="middle" font-size="11.5" fill="#94a3b8">mode_scope = midnight</text>

            <rect x="26" y="190" width="217" height="58" rx="6" fill="#141c2c" stroke="#a78bfa" stroke-width="1.5" />
            <text x="134" y="212" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">/AV 请求</text>
            <text x="134" y="232" text-anchor="middle" font-size="11.5" fill="#94a3b8">mode_scope = av（预留 PIN 位）</text>

            <rect x="26" y="262" width="217" height="40" rx="6" fill="#141c2c" stroke="#f87171" stroke-dasharray="4 3" />
            <text x="134" y="287" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f87171">/full 与无前缀 → 停用提示 / 410</text>

            <rect x="26" y="308" width="217" height="36" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="134" y="330" text-anchor="middle" font-size="11.5" fill="#94a3b8">admin_tokens → 仅 /api/admin/*</text>

            <line x1="257" y1="150" x2="300" y2="150" stroke="#94a3b8" stroke-width="1.8" marker-end="url(#arr3)" />

            <rect x="302" y="14" width="356" height="340" rx="10" fill="#0d1320" stroke="#f87171" stroke-width="1.6" />
            <text x="318" y="36" font-size="12.5" font-weight="600" fill="#f87171">单一守门员 authorize()（domain/auth）</text>

            <rect x="318" y="48" width="324" height="36" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="330" y="70" font-size="11.5" fill="#f3f6fb">① 校验 token_hash 有效、未过期、未撤销（401）</text>

            <rect x="318" y="90" width="324" height="36" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="330" y="112" font-size="11.5" fill="#f3f6fb">② 校验 permission_version（同进程≤5s/跨≤30s）</text>

            <rect x="318" y="132" width="324" height="36" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="330" y="154" font-size="11.5" fill="#f3f6fb">③ 凭据分型：admin 禁播、client 禁管理（403）</text>

            <rect x="318" y="174" width="324" height="36" rx="6" fill="#141c2c" stroke="#f87171" />
            <text x="330" y="196" font-size="11.5" font-weight="600" fill="#f3f6fb">④ cred.mode_scope == requested_mode（换前缀→404）</text>

            <rect x="318" y="216" width="324" height="36" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="330" y="238" font-size="11.5" fill="#f3f6fb">⑤ 查 user_mode_grants 未撤销且允许 action（403）</text>

            <rect x="318" y="258" width="324" height="36" rx="6" fill="#141c2c" stroke="#f87171" />
            <text x="330" y="280" font-size="11.5" font-weight="600" fill="#f3f6fb">⑥ 反查资源归属 work.space == mode（字幕/图→404）</text>

            <rect x="318" y="300" width="324" height="40" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="330" y="324" font-size="11.5" fill="#f3f6fb">⑦ Web adult_mode 参数只许收窄，禁传 all/full</text>

            <line x1="658" y1="150" x2="698" y2="150" stroke="#94a3b8" stroke-width="1.8" marker-end="url(#arr3)" />

            <rect x="700" y="14" width="268" height="340" rx="10" fill="#0d1320" stroke="#34d399" stroke-width="1.4" />
            <text x="716" y="36" font-size="12.5" font-weight="600" fill="#34d399">全表面零侧信道输出</text>

            <rect x="714" y="52" width="240" height="42" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="726" y="70" font-size="11.5" font-weight="600" fill="#f3f6fb">列表 / 搜索 / 人物 / 计数</text>
            <text x="726" y="86" font-size="11.5" fill="#94a3b8">跨空间计数与建议恒为 0</text>

            <rect x="714" y="104" width="240" height="42" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="726" y="122" font-size="11.5" font-weight="600" fill="#f3f6fb">字幕流 / 视频流 / PlaybackInfo</text>
            <text x="726" y="138" font-size="11.5" fill="#94a3b8">msid 反查 work.space 彻底堵漏洞</text>

            <rect x="714" y="156" width="240" height="42" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="726" y="174" font-size="11.5" font-weight="600" fill="#f3f6fb">图片与海报代理</text>
            <text x="726" y="190" font-size="11.5" fill="#94a3b8">去 public 缓存头，改 private + Vary</text>

            <rect x="714" y="208" width="240" height="42" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="726" y="226" font-size="11.5" font-weight="600" fill="#f3f6fb">缓存命名空间硬隔离</text>
            <text x="726" y="242" font-size="11.5" fill="#94a3b8">key = mode:user:pvN:subkey</text>

            <rect x="714" y="260" width="240" height="80" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="726" y="280" font-size="11.5" font-weight="600" fill="#f5b942">/full 存量安全退场五步</text>
            <text x="726" y="298" font-size="11.5" fill="#94a3b8">S0 停新签 → S1 逐台盘点 →</text>
            <text x="726" y="314" font-size="11.5" fill="#94a3b8">S2 固定提示页 → S3 逐台撤权 →</text>
            <text x="726" y="330" font-size="11.5" fill="#94a3b8">S4 删分支（不删任何作品账本）</text>
          </svg></div><div class="guide-grid" style="margin-top:12px"><div class="g-box"><h4>图片硬隔离与防 SSRF 封口（C1/C5）</h4><ul><li>无前缀 <code>/emby/Items/{id}/Images/</code> 严禁窥探 AV 作品，并按当前账号授权复核作品归属空间；</li><li>匿名图片快通道同步复核分空间独立锁密码（设锁空间未登录一律拒绝）；</li><li><code>GET /api/v1/persons/avdb-image</code> 强校验登录与 AV 空间权限，严格限制相对路径白名单并拦截内网/回环 IP 防 SSRF。</li></ul></div><div class="g-box"><h4>凭据最小权限与加密落盘（C5）</h4><ul><li><code>AdminToken</code> 物理独立，禁止写个人观影状态；单空间 <code>ApiToken</code> / 会话严格绑定 <code>mode_scope</code>；</li><li>外部 Emby 源新接入与重登后的 <code>access_token</code> 与密码统一经 Fernet 加密存储（<code>access_token_enc</code> / <code>password_enc</code>），同时向下兼容存量源平滑读取。</li></ul></div></div>`},{id:"guide-09",title:"九、播放选线、30 天无密钥缓存、四级失效自愈、切线审计与缺源中心",html:`<div class="note">按需跨服聚合无密钥落盘 30 天（无源 7 天），支持流式代理 / 302 直连双模式与四级失效自愈（同服换线→跨服秒切→强制重查→踢坏线）；<b>V3 强制写 <code>playback_routing_logs</code> 切线审计</b>，选 A 切 B 如实可见绝不静默冒充；缺源中心支持一键推 <b>MP（常规/午夜）</b> 与 <b>AVDB（AV）</b> 订阅。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 400" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_pb" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="20" y="14" width="180" height="36" rx="6" fill="#0d1320" stroke="#60a5fa" stroke-width="1.5" />
            <text x="110" y="37" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">Vidora 客户端</text>
            <line x1="110" y1="50" x2="110" y2="385" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 4" />

            <rect x="255" y="14" width="190" height="36" rx="6" fill="#0d1320" stroke="#f87171" stroke-width="1.5" />
            <text x="350" y="37" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">VL 网关 &amp; authorize()</text>
            <line x1="350" y1="50" x2="350" y2="385" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 4" />

            <rect x="505" y="14" width="195" height="36" rx="6" fill="#0d1320" stroke="#60a5fa" stroke-width="1.5" />
            <text x="602" y="37" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">路由 + 30天缓存 + 自愈</text>
            <line x1="602" y1="50" x2="602" y2="385" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 4" />

            <rect x="765" y="14" width="195" height="36" rx="6" fill="#0d1320" stroke="#34d399" stroke-width="1.5" />
            <text x="862" y="37" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">基本盘 / 供源池 Emby</text>
            <line x1="862" y1="50" x2="862" y2="385" stroke="rgba(255,255,255,.15)" stroke-dasharray="4 4" />

            <line x1="110" y1="78" x2="342" y2="78" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_pb)" />
            <text x="226" y="71" text-anchor="middle" font-size="11.5" fill="#f3f6fb">1. POST /{mode}/Items/{id}/PlaybackInfo</text>

            <line x1="350" y1="108" x2="594" y2="108" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_pb)" />
            <text x="472" y="101" text-anchor="middle" font-size="11.5" fill="#f3f6fb">2. 校验 scope + work.space 匹配，同片并发去重锁</text>

            <rect x="492" y="120" width="220" height="52" rx="6" fill="#0d1320" stroke="#60a5fa" />
            <text x="602" y="140" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">30天无密钥落盘缓存（无源7天）</text>
            <text x="602" y="158" text-anchor="middle" font-size="11.5" fill="#94a3b8">仅露 current · 同体积去重 · 限频防狂扫</text>

            <line x1="594" y1="190" x2="118" y2="190" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_pb)" />
            <text x="356" y="183" text-anchor="middle" font-size="11.5" fill="#f3f6fb">3. 返回带 /{mode} 前缀的脱敏线路名（流式代理 / 302 直连双模式，零露上游 IP/Token）</text>

            <line x1="110" y1="224" x2="342" y2="224" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_pb)" />
            <text x="226" y="217" text-anchor="middle" font-size="11.5" fill="#f3f6fb">4. 用户选定线路 A → GET /{mode}/Videos/.../stream</text>

            <line x1="350" y1="254" x2="854" y2="254" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_pb)" />
            <text x="602" y="247" text-anchor="middle" font-size="11.5" fill="#f3f6fb">5. 优先直走线路 A（真实设备透传）；若失效触发四级自愈：</text>

            <rect x="480" y="268" width="244" height="66" rx="6" fill="#0d1320" stroke="#f5b942" stroke-width="1.5" />
            <text x="602" y="287" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f5b942">6. 四级自愈 + 强制切线审计</text>
            <text x="602" y="305" text-anchor="middle" font-size="11.5" fill="#94a3b8">①同服换线 → ②跨服秒切 → ③强制重查 → ④踢坏线</text>
            <text x="602" y="322" text-anchor="middle" font-size="11.5" fill="#f3f6fb">写 playback_routing_logs（requested=A, actual=B）</text>

            <line x1="854" y1="360" x2="118" y2="360" stroke="#34d399" stroke-width="1.8" marker-end="url(#arr_pb)" />
            <text x="486" y="352" text-anchor="middle" font-size="11.5" font-weight="600" fill="#34d399">7. 出流播放 + 详情/诊断面板如实标出实际命中线路 B（绝不冒充 A）</text>
          </svg></div><div class="rule-box" style="margin-top:12px"><h4>AV 线路缓存一致性与选线/进度解耦（C10/C13）</h4><p class="note">内存 5 分钟热缓存完整保留 <code>av_hidden_censored_count</code> 与 <code>av_fallback_censored</code> 提示，并与「显示全部版本」键严格隔离不串流；30 天 DB 缓存水合透传原生无码标记，杜绝二次打开误判有码。播片线路全部停用时仅停选线，不影响该服开启的进度/收藏/历史同步。</p></div>`},{id:"guide-10",title:"十、入库状态、收藏抑制、高清海报策略（方案 A）与全局卡片规范",html:`<div class="note">判断顺序固定：<b>先看基本盘有没有资源，再看 VL 有没有记账记录</b>。卡片主标全局定死：<b>普通未入库</b>显蓝灰 <code>未入库</code>（不计总数）、<b>VL 未入库</b>显橙色 <code>未入库</code>（计总数）、<b>基本盘已入库</b>无负向标；若外部供源服有可播线路，在未入库旁正交叠加青绿辅标 <code>外服可播</code>（不改归属）。AV 视图按子菜单容器 100% 统一横/竖画幅，异形图由服务端高斯模糊底图居中无损合成不切脸。</div>
        <div class="vision-grid" style="margin-top:10px">
          <div class="v-card"><div class="v-num">HD POSTER · 方案 A（均衡高清档）</div><h3>主海报 900px / w780 · 背景图 1920px / original</h3><p>影视与 AV Emby 取图升至 <code>maxWidth=900, quality=92</code>（背景图 <code>1920, q92</code>），TMDB 主海报 <code>w780</code>、背景图 <code>original</code>、站外搜索 <code>w500</code>；AVDB 直取高清原图。Retina 屏与 4K 电视均锐利清晰，6,500 部约占 1.2–1.8 GB。</p></div>
          <div class="v-card"><div class="v-num">SILENT UPGRADE · 存量静默高清重拉</div><h3>低分旧图后台升级，人工锁永不覆盖</h3><p>可在「设置与维护 → 同步与配置」一键触发后台低速扫描本地宽度 <code>&lt; 650px</code> 的历史低分海报并原子替换为高清版；仅在新图更清晰时覆盖，人工上传锁定的海报永久保护。</p></div>
        </div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 340" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr_fav" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="12" y="12" width="956" height="145" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="26" y="34" font-size="12.5" font-weight="600" fill="#f3f6fb">一、VL 总数与两种未入库流转（VL 总数 = 已入库 + VL 未入库；AV 分显账本数与可播数）</text>

            <rect x="28" y="54" width="215" height="84" rx="8" fill="#141c2c" stroke="#94a3b8" />
            <text x="135" y="78" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f3f6fb">普通未入库（蓝灰标）</text>
            <text x="135" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">无 VL 记账 · 仅临时显示</text>
            <text x="135" y="118" text-anchor="middle" font-size="11.5" font-weight="600" fill="#94a3b8">❌ 不计入 VL 总数</text>

            <line x1="243" y1="96" x2="322" y2="96" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_fav)" />
            <text x="282" y="86" text-anchor="middle" font-size="11.5" fill="#f3f6fb">收藏/想看/评分</text>
            <text x="282" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">订阅/导入建账</text>

            <rect x="325" y="54" width="240" height="84" rx="8" fill="#141c2c" stroke="#f5b942" stroke-width="1.6" />
            <text x="445" y="78" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f5b942">VL 未入库（橙色标）</text>
            <text x="445" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">VL 已记账 · 基本盘尚无资源</text>
            <text x="445" y="118" text-anchor="middle" font-size="11.5" font-weight="600" fill="#34d399">✅ 计入总数（取消收藏仍留账）</text>

            <line x1="565" y1="96" x2="642" y2="96" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_fav)" />
            <text x="604" y="86" text-anchor="middle" font-size="11.5" fill="#f3f6fb">Emby 基本盘</text>
            <text x="604" y="112" text-anchor="middle" font-size="11.5" fill="#94a3b8">查库已有</text>

            <rect x="645" y="54" width="160" height="84" rx="8" fill="#141c2c" stroke="#34d399" stroke-width="1.6" />
            <text x="725" y="78" text-anchor="middle" font-size="12.5" font-weight="600" fill="#34d399">已入库（无徽标）</text>
            <text x="725" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">基本盘有真实资源</text>
            <text x="725" y="118" text-anchor="middle" font-size="11.5" font-weight="600" fill="#34d399">✅ 计入总数 &amp; KPI</text>

            <line x1="805" y1="96" x2="835" y2="96" stroke="#f87171" stroke-width="1.5" marker-end="url(#arr_fav)" />
            <rect x="838" y="54" width="114" height="84" rx="8" fill="#141c2c" stroke="#f87171" />
            <text x="895" y="80" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f87171">手动删除</text>
            <text x="895" y="98" text-anchor="middle" font-size="11.5" fill="#94a3b8">写 tombstones</text>
            <text x="895" y="116" text-anchor="middle" font-size="11.5" fill="#f87171">移出总数</text>

            <rect x="12" y="172" width="956" height="156" rx="10" fill="#0d1320" stroke="rgba(255,255,255,.15)" />
            <text x="26" y="194" font-size="12.5" font-weight="600" fill="#f3f6fb">二、收藏双层状态机（none / want / loved）与持续抑制防线</text>

            <rect x="28" y="214" width="185" height="96" rx="8" fill="#141c2c" stroke="#60a5fa" stroke-width="1.5" />
            <text x="120" y="238" text-anchor="middle" font-size="12.5" font-weight="600" fill="#60a5fa">want · 想看</text>
            <text x="120" y="258" text-anchor="middle" font-size="11.5" fill="#94a3b8">外部 7 台影视服同步红心</text>
            <text x="120" y="276" text-anchor="middle" font-size="11.5" fill="#94a3b8">进待观看 / 观看中</text>
            <text x="120" y="294" text-anchor="middle" font-size="11.5" fill="#94a3b8">看完自动清除想看</text>

            <line x1="213" y1="262" x2="295" y2="262" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr_fav)" />
            <text x="254" y="252" text-anchor="middle" font-size="11.5" fill="#f3f6fb">VL内再点</text>
            <text x="254" y="278" text-anchor="middle" font-size="11.5" fill="#94a3b8">或评分≥8</text>

            <rect x="298" y="214" width="245" height="96" rx="8" fill="#141c2c" stroke="#34d399" stroke-width="1.6" />
            <text x="420" y="238" text-anchor="middle" font-size="12.5" font-weight="600" fill="#34d399">loved · 真收藏（绿「藏」）</text>
            <text x="420" y="258" text-anchor="middle" font-size="11.5" fill="#94a3b8">VL Web / 三虚拟服 / AV 双服 / 评分≥8</text>
            <text x="420" y="276" text-anchor="middle" font-size="11.5" fill="#94a3b8">• want 绝不降级已有 loved</text>
            <text x="420" y="294" text-anchor="middle" font-size="11.5" fill="#94a3b8">• 看完不自动取消真收藏</text>

            <line x1="543" y1="262" x2="625" y2="262" stroke="#f87171" stroke-width="1.6" marker-end="url(#arr_fav)" />
            <text x="584" y="252" text-anchor="middle" font-size="11.5" fill="#f87171">手动取消</text>
            <text x="584" y="278" text-anchor="middle" font-size="11.5" fill="#94a3b8">不回传基本盘</text>

            <rect x="628" y="214" width="324" height="96" rx="8" fill="#141c2c" stroke="#f87171" stroke-width="1.5" />
            <text x="790" y="238" text-anchor="middle" font-size="12.5" font-weight="600" fill="#f87171">持续抑制（favorite_suppressions）</text>
            <text x="790" y="258" text-anchor="middle" font-size="11.5" fill="#94a3b8">• Emby / Trakt / 对账 / 改评分≥8 均不得复活</text>
            <text x="790" y="276" text-anchor="middle" font-size="11.5" fill="#94a3b8">• 作品重分类或身份合并时随 work_id 迁移</text>
            <text x="790" y="294" text-anchor="middle" font-size="11.5" fill="#f3f6fb">• 仅用户显式重新点收藏才释放抑制</text>
          </svg></div><div class="rule-box" style="margin-top:12px"><h4>墓碑回收站双维筛选与可控彻底清除（C4）</h4><p class="note">自动同步严格遵守「只增不减」永不删库；手动删除与空壳清理进入按空间隔离的墓碑回收站，支持按<b>来源/原因</b>（空目录/合集壳、手动删除、批量清理、合并去重）与<b>空间作品分类</b>双维筛选、单条/批量无损恢复及手动彻底清除。默认彻底清除会安全级联删除 <code>Work</code> 及全部 24 张关联子表与海报缓存，仅保留极轻量防复活指纹（<code>scope="fingerprint"</code>，不占主列表且阻止下轮同步扫回）；弹窗支持勾选「同时解除防复活」以允许下次同步重新入库。</p></div>`},{id:"guide-11",title:"十一、个人状态全员单轨、进度仲裁、“一剧一条”投影与极速性能引擎",html:`<div class="note">含超管在内全员单轨入 <code>user_work_state / user_episode_state</code>；人工锁最高优先，源码彻底删除盲写 <code>Played: False</code>；写时投影表 <code>user_work_projection</code> 严格「一剧一条」+ 诚实三时间 <code>NULLS LAST</code>（彻底根治《雪中悍刀行》多集散落与存量补时间霸榜）；PG Outbox 强制 GET 回读验真；AV 基本盘 读空或骤降 ≥30% 自动熔断；60s SWR 分区快照 + 离线海报零 DB 直出（<code>private + Vary</code>）。</div>
        <div class="svg-wrap" style="margin-top:10px;overflow-x:auto"><svg viewBox="0 0 980 415" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <marker id="arr4" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8" />
              </marker>
            </defs>

            <rect x="14" y="18" width="180" height="72" rx="8" fill="#0d1320" stroke="rgba(255,255,255,.15)" stroke-width="1.4" />
            <text x="104" y="42" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">四类入站事件</text>
            <text x="104" y="60" text-anchor="middle" font-size="11.5" fill="#94a3b8">手动点已看/收藏</text>
            <text x="104" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">Vidora / Emby / Trakt(非AV)</text>

            <line x1="194" y1="54" x2="224" y2="54" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr4)" />

            <rect x="226" y="18" width="190" height="72" rx="8" fill="#0d1320" stroke="#60a5fa" stroke-width="1.4" />
            <text x="321" y="42" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f3f6fb">① 幂等与防回声门禁</text>
            <text x="321" y="60" text-anchor="middle" font-size="11.5" fill="#94a3b8">idempotency_key UNIQUE</text>
            <text x="321" y="76" text-anchor="middle" font-size="11.5" fill="#94a3b8">命中自身回写→echo_verified</text>

            <line x1="416" y1="54" x2="446" y2="54" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr4)" />

            <rect x="448" y="18" width="225" height="72" rx="8" fill="#0d1320" stroke="#f87171" stroke-width="1.6" />
            <text x="560" y="42" text-anchor="middle" font-size="11.5" font-weight="600" fill="#f87171">② 人工锁最高优先级门禁</text>
            <text x="560" y="60" text-anchor="middle" font-size="11.5" fill="#94a3b8">manual_locked=true 且来源自动</text>
            <text x="560" y="76" text-anchor="middle" font-size="11.5" fill="#f3f6fb">直接拒绝落审计，零覆盖</text>

            <line x1="673" y1="54" x2="703" y2="54" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr4)" />

            <rect x="705" y="18" width="260" height="72" rx="8" fill="#0d1320" stroke="#60a5fa" stroke-width="1.6" />
            <text x="835" y="40" text-anchor="middle" font-size="11.5" font-weight="600" fill="#60a5fa">③ 确定性仲裁器（全员单轨）</text>
            <text x="835" y="58" text-anchor="middle" font-size="11.5" fill="#94a3b8">含超管统一写 user_work/episode_state</text>
            <text x="835" y="75" text-anchor="middle" font-size="11.5" fill="#f3f6fb">已看永不回退 · 三时间彻底分离</text>

            <line x1="835" y1="90" x2="835" y2="128" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr4)" />
            <line x1="835" y1="110" x2="310" y2="110" stroke="#94a3b8" stroke-width="1.5" />
            <line x1="310" y1="110" x2="310" y2="128" stroke="#94a3b8" stroke-width="1.6" marker-end="url(#arr4)" />

            <rect x="14" y="130" width="520" height="270" rx="10" fill="#0d1320" stroke="#34d399" stroke-width="1.5" />
            <text x="30" y="154" font-size="12.5" font-weight="600" fill="#34d399">读路径 · 事务内刷新写时投影表（user_work_projection）</text>

            <rect x="30" y="168" width="488" height="62" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="44" y="188" font-size="11.5" font-weight="600" fill="#f3f6fb">单剧唯一代表项计算（PK: user_id + work_id）</text>
            <text x="44" y="206" font-size="11.5" fill="#94a3b8">• 剧集在看：仅选最近真实观测的 1 个未完成集进 resume_episode_id</text>
            <text x="44" y="222" font-size="11.5" fill="#94a3b8">• 整剧已看：in_resume = false（自动移出继续观看，保留集级历史）</text>

            <rect x="30" y="240" width="488" height="64" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="44" y="260" font-size="11.5" font-weight="600" fill="#f3f6fb">诚实时间轴（消灭 118 部存量电影挤满前 50 事故）</text>
            <text x="44" y="278" font-size="11.5" fill="#94a3b8">• watched_at（真实播放）与 observed_at（真实 ticks 变动）分开存</text>
            <text x="44" y="294" font-size="11.5" fill="#94a3b8">• 迁移/补时间永不刷 observed_at；排序严格 NULLS LAST，禁 or utcnow()</text>

            <rect x="30" y="314" width="488" height="72" rx="6" fill="#141c2c" stroke="#34d399" />
            <text x="44" y="334" font-size="11.5" font-weight="600" fill="#34d399">唯一查询源头（Emby 网关与 Web 管理台同源）</text>
            <text x="44" y="352" font-size="11.5" fill="#94a3b8">• /Items/Resume：一剧一条，毫秒级出结果（雪中绝不拆成 E01/E02/E04）</text>
            <text x="44" y="368" font-size="11.5" fill="#94a3b8">• 观看历史：按作品主卡聚合，展开看逐集明细，支持 AV 无 TMDB 作品</text>

            <rect x="554" y="130" width="412" height="270" rx="10" fill="#0d1320" stroke="#f5b942" stroke-width="1.5" />
            <text x="570" y="154" font-size="12.5" font-weight="600" fill="#f5b942">外推路径 · PG Outbox + 强制回读校验</text>

            <rect x="570" y="168" width="380" height="58" rx="6" fill="#141c2c" stroke="rgba(255,255,255,.15)" />
            <text x="584" y="188" font-size="11.5" font-weight="600" fill="#f3f6fb">1. 写入 sync_outbox（带 origin_event_id）</text>
            <text x="584" y="206" font-size="11.5" fill="#94a3b8">vl-worker 用 FOR UPDATE SKIP LOCKED 异步消费</text>

            <rect x="570" y="236" width="380" height="68" rx="6" fill="#141c2c" stroke="#f87171" />
            <text x="584" y="256" font-size="11.5" font-weight="600" fill="#f87171">2. 彻底废除盲写 Played: False</text>
            <text x="584" y="274" font-size="11.5" fill="#94a3b8">目标服已看且无人工标未看命令时，绝不打回未看；</text>
            <text x="584" y="290" font-size="11.5" fill="#94a3b8">反过来把已看态同步回 VL 保护用户心血</text>

            <rect x="570" y="314" width="380" height="72" rx="6" fill="#141c2c" stroke="#f5b942" />
            <text x="584" y="334" font-size="11.5" font-weight="600" fill="#f3f6fb">3. POST 后强制 GET 回读验真</text>
            <text x="584" y="352" font-size="11.5" fill="#94a3b8">• ticks + Played + Date 三项吻合 → verified</text>
            <text x="584" y="368" font-size="11.5" fill="#94a3b8">• 不一致 → verify_failed 重试；只读源标 read_only</text>
          </svg></div><div class="guide-grid" style="margin-top:12px"><div class="g-box"><h4>PostgreSQL 短事务并发红线（C22）</h4><p class="note">全仓严格执行「读配置 → 关/提交事务 → 外网执行 → 短事务落库」：同步拉库、TMDB 补全、AVDB 拉取、多源并发探源线程池、海报拉取与 600s WebDAV 远程备份上传均在 DB 事务外运行，彻底根治 PG 60s <code>idle-in-transaction</code> 杀连接。</p></div><div class="g-box"><h4>观看历史诚实时间轴（C9）</h4><p class="note">仅真实播放/完播与手动标已看写 <code>vidora</code>/<code>manual</code>/<code>emby</code>/<code>trakt</code> 来源与 <code>WatchEvent</code>；同步补录绝不冒充具体日期，AV 无日期在看条目置底归入「时间未知」。</p></div><div class="g-box"><h4>逐服顺序同步与 SWR 上下文安全（C6/C11）</h4><p class="note">全量进度同步按界面展示顺序逐服执行并回报实时进展、结束时间与耗时；SWR 后台刷新完整拷贝 <code>contextvars</code> 并区分 <code>_NO_CONTEXT</code>，杜绝超管/普通用户与空间上下文串台。</p></div></div>`},{id:"guide-12",title:"十二、核心数据表全景、V3.5 日常高频场景与安全挂载红线",html:`<div class="sc-list">
          <div class="sc-item"><div class="sc-q">1. 港台 / 90 年代 / 4K 杜比精准挑片</div><div class="sc-a">顶部三空间快捷筛选条组合地区 × 年代 × 高分 × 画质（午夜支持质感分级、AV 融合分类×年份×中字×画质），配合首页/尾页/页码直达分页与站外联合搜索（TMDB / AVDB），秒级挑片或一键推订阅。</div></div>
          <div class="sc-item"><div class="sc-q">2. 看完很多片快速补打分 &amp; 反差榜</div><div class="sc-a">进「评分中心」双列极速补打分，0.5 秒出 1–10 分（影视静默回写 Trakt，AV 纯本地）；支持公评反差排序。</div></div>
          <div class="sc-item"><div class="sc-q">3. 午夜独立浏览 / 客厅设备零露出</div><div class="sc-a">Web 侧边栏切「午夜」（按 <code>Esc</code> 0.1s 锁回常规）；客厅 Vidora 仅挂 <code>/regular</code> 独立凭据天然硬隔离。</div></div>
          <div class="sc-item"><div class="sc-q">4. 定制 Vidora 首页顺序与双形态</div><div class="sc-a">进「映射设置」按空间拖拽调序、切精细主库/8大类、切平铺↔合集、任意片单一键升为主映射。</div></div>
          <div class="sc-item"><div class="sc-q">5. 一键选用智能场景推荐模板</div><div class="sc-a">进「智能片单工作台」看 8 个模板实时命中数（可播高分未看 / 4K 试机 / 睡前轻观影…），一键启用。</div></div>
          <div class="sc-item"><div class="sc-q">6. 查缺源、测速与一键推 MP / AVDB 订阅</div><div class="sc-a">进「缺源中心」排查全服无源/主服断源一键推订阅；供源池一键全服测速与切流式代理/302。</div></div>
          <div class="sc-item"><div class="sc-q">7. AV 刷中字无码破解 &amp; 私拍创作者合集</div><div class="sc-a">Vidora 连 <code>/AV</code>：有码进有码、无码破解进无码破解并路由对应线；碎片小视频按创作者聚合合集卡。</div></div>
          <div class="sc-item"><div class="sc-q">8. 跨设备看 AV 同步进度（永久禁 Trakt）</div><div class="sc-a">手机/iPad/TV 均连本地 <code>/AV</code>，所有进度/收藏/评分纯本地实时互通，零外发 Trakt。</div></div>
          <div class="sc-item"><div class="sc-q">9. 上游删片跑路或换新 NAS 1 分钟复活</div><div class="sc-a">离线海报、评分、手动锁、持续抑制与智能片单纹丝不动；全量备份自动排除三类凭据表并保留撤权水位，防旧凭据复活。</div></div>
          <div class="sc-item"><div class="sc-q">10. 站外全网搜片 &amp; 管理员手动改 TMDB / 高清海报升级</div><div class="sc-a">顶部搜索框同步联动全网 TMDB（常规/午夜）或 AVDB（AV）直接想看/推订阅；详情页支持管理员手动修正 TMDB ID、标题、年份与形态并即时重拉高清海报。</div></div>
          <div class="sc-item"><div class="sc-q">11. 墓碑回收站按类一键清理 500+ 空壳防复活</div><div class="sc-a">进「墓碑回收站」按来源（Emby 空目录/合集壳）与作品分类筛选，勾选或点「一键清除当前筛选」彻底清理脏数据并保留轻量防复活指纹，下轮同步永不扫回。</div></div>
          <div class="sc-item"><div class="sc-q">12. 播放器与 Web 端演员库内外全集探索</div><div class="sc-a">点选任意演员/女优即聚合展示库内已有 + 库外未入库全集（AVDB 异常时自动 45s 熔断降级至 AV 供源服并补代理封面），可一键收藏或直推订阅。</div></div>
        </div>
        <div class="guide-grid" style="margin-top:14px">
          <div class="g-box">
            <h3>三独立虚拟服挂载红线（已取消 /full 与无前缀）</h3>
            <ul>
              <li><b>三独立入口</b>：常规 <code>/regular</code>（<code>/常规</code>）、午夜 <code>/midnight</code>（<code>/午夜</code>）、AV <code>/AV</code>；支持环境变量 <code>VL_SPACE_PATHS</code> 配置隐蔽路径并隐藏默认后缀。</li>
              <li><b>数据表全景（Alembic 0006）</b>：身份与 AV（<code>works / av_work_meta / av_work_identifiers / file_fingerprints / classification_decisions</code>）、单轨与投影（<code>user_work_state / user_episode_state / user_work_projection / favorite_suppressions / playback_events</code>）、权限与可靠分发（<code>user_mode_grants / api_tokens / admin_tokens / sync_outbox / playback_routing_logs</code>）。</li>
            </ul>
          </div>
          <div class="g-box">
            <h3>分空间独立加锁与数据防灾红线</h3>
            <ul>
              <li><b>独立账密与单空间踢线</b>：可在「同步与配置 → 挂载指南」为午夜 / AV 单独设置 <code>login_alias</code> 与 <code>space_password_hash</code>，改锁只踢本空间旧会话，不影响客厅常规服；严禁直接暴露公网。</li>
              <li><b>只增不减铁律</b>：外部删片、取消收藏、基本盘读空熔断均永不自动删库；任何时候不删除历史冷备。</li>
            </ul>
          </div>
        </div><div class="g-box" style="margin-top:14px"><h3>已冻结核心业务契约速查表（C1 ~ C29 · 与 <code>ARCHITECTURE.md</code> 同源）</h3><table><thead><tr><th style="width:74px">编号</th><th style="width:140px">契约领域</th><th>核心底线要求</th></tr></thead><tbody><tr><td><code>C1–C2</code></td><td>空间硬隔离 &amp; AV 零外泄</td><td>三空间独立鉴权/海报目录/无前缀禁窥 AV/<code>pending</code> 不透出；代码层永禁向 TMDB / Trakt / MP 发 AV 数据。</td></tr><tr><td><code>C3–C4</code></td><td>人工锁 &amp; 墓碑可控清理</td><td>人工锁最高优先；自动同步只增不减；回收站支持双维筛选、批量恢复及 24 子表安全彻底清除（默认留防复活指纹）。</td></tr><tr><td><code>C5–C6</code></td><td>最小权限 &amp; 单轨投影</td><td><code>AdminToken</code>/<code>ApiToken(mode_scope)</code>/Fernet 加密 Token 严格分离；追看一剧一条，SWR 后台刷新保留用户上下文。</td></tr><tr><td><code>C7–C8</code></td><td>收藏分层 &amp; 评分金字塔</td><td>VL Web/三虚拟服/AV 双服/≥8 分 = 真收藏 <code>loved</code>，外部 7 台影视服 = <code>want</code>；1–10 整分无 <code>/10</code>，≥9 分/重刷进百看不厌，10 分殿堂含普通用户 overlay。</td></tr><tr><td><code>C9–C11</code></td><td>诚实时间 &amp; 多服顺序同步</td><td>真实完播写来源与事件，同步补录不冒充日期；播片停线与进度同步解耦；全量逐服顺序执行，外部已看绝不被误清回未看。</td></tr><tr><td><code>C12–C14</code></td><td>AV 外部同步 &amp; 线路/首页净化</td><td>外部 Porn 服 4 守卫自动建 AV <code>intent</code> + 番号双向推进度；精准番号聚合 + 无码纯净过滤；AV 大海报/Latest 严禁混片/空壳。</td></tr><tr><td><code>C15–C17</code></td><td>零硬依赖 &amp; 空壳/高清海报</td><td>无 AVDB 或 503 优雅降级；0 字节空壳强清 TMDB 并入回收站，分类计数排除墓碑与 <code>pending</code>；方案 A 均衡高清海报分空间落盘。</td></tr><tr><td><code>C18–C19</code></td><td>分页状态 &amp; 交互文案统一</td><td>全站统一「首页/上一页/下一页/尾页/跳转」且改状态不跳回第 1 页；整行点击折叠；AV 文案彻底去影视化。</td></tr><tr><td><code>C20–C21</code></td><td>演员全集 &amp; 命名实体/片单</td><td>Web/播放器均展库内外全集（AVDB 优先→AV 供源服兜底带封面）；命名实体支持全容器 <code>ParentId</code>；智能片单禁混 AV。</td></tr><tr><td><code>C22–C24</code></td><td>短事务 &amp; 熔断 &amp; 回归守护</td><td>外网请求/探源/WebDAV 上传严禁持 DB 事务；AVDB 禁环境代理 <code>trust_env=False</code> + 45s 熔断；契约固化文档并以单测守护。</td></tr><tr><td><code>C25–C26</code></td><td>全局四态口径 &amp; AV 统一画幅</td><td>卡片主标定死蓝灰 <code>未入库</code> / 橙色 <code>未入库</code> / 已入库无标 + 青绿 <code>外服可播</code> 辅标；AV 按子菜单容器统一横/竖画幅，异形图服务端高斯模糊居中合成不切脸，Emby 同步输出画幅比例与版本 Tag。</td></tr><tr><td><code>C27–C29</code></td><td>单服进度 &amp; AV 兼容 &amp; URL 前缀</td><td>支持任意「进度:开」节点单独同步进度；外部 AV 服补齐回空回退链与无番号指纹归档；全站图片 URL 强制经 <code>work_image_url()</code> 带空间前缀杜绝 AV 404；Gemini AI 严守常规/午夜域、AV 零外泄。</td></tr></tbody></table></div>`}],u={style:{display:"flex","align-items":"flex-end","justify-content":"space-between",gap:"12px","margin-bottom":"14px","flex-wrap":"wrap"}},_={style:{display:"flex",gap:"8px","flex-wrap":"wrap"}},V={style:{display:"flex","flex-direction":"column",gap:"10px"}},A=["id"],D=["aria-expanded","onClick","onKeydown"],T={class:"guide-head-left"},B={class:"guide-num"},C={class:"guide-title"},I={class:"note guide-hint"},L=["innerHTML"],S=b({__name:"GuideView",setup(P){const e=z([0]);function c(l){e.value.includes(l)?e.value=e.value.filter(i=>i!==l):e.value=[...e.value,l]}function y(l){return String(l||"").replace(/^[一二三四五六七八九十]+、\s*/,"")}return(l,i)=>(x(),d("div",null,[t("div",u,[i[2]||(i[2]=t("div",null,[t("div",{style:{display:"flex","align-items":"center",gap:"8px","flex-wrap":"wrap","margin-bottom":"4px"}},[t("h1",{style:{margin:"0","font-size":"21px"}},"Virtual Library V3.5 · 冻结架构基线（C1–C24）与 12 大流程图解"),t("span",{class:"pill blue"},"Architecture Frozen · C1–C24")]),t("div",{class:"note"},"常规 / 午夜 / AV 三空间硬隔离 · 永久 work_id 资产账本 · 收藏分级与墓碑可控清理 · PG 短事务红线 · 整行点击标题栏即可折叠/展开")],-1)),t("div",_,[t("button",{type:"button",class:"btn ghost sm",onClick:i[0]||(i[0]=o=>e.value=s(a).map((n,f)=>f))},"全部展开 ("+r(s(a).length)+")",1),t("button",{type:"button",class:"btn ghost sm",onClick:i[1]||(i[1]=o=>e.value=[])},"全部收起")])]),t("div",V,[(x(!0),d(g,null,w(s(a),(o,n)=>(x(),d("div",{id:o.id,key:o.id,class:h(["card guide-card",{"is-open":e.value.includes(n)}]),style:{"margin-bottom":"0"}},[t("div",{class:"guide-head",role:"button",tabindex:"0","aria-expanded":e.value.includes(n),onClick:f=>c(n),onKeydown:k(m(f=>c(n),["prevent"]),["enter"])},[t("div",T,[(x(),d("svg",{class:h(["guide-chev",{open:e.value.includes(n)}]),viewBox:"0 0 24 24",fill:"none",stroke:"currentColor","stroke-width":"2.3","stroke-linecap":"round","stroke-linejoin":"round"},[...i[3]||(i[3]=[t("polyline",{points:"6 9 12 15 18 9"},null,-1)])],2)),t("span",B,r(String(n+1).padStart(2,"0")),1),t("strong",C,r(y(o.title)),1)]),t("span",I,r(e.value.includes(n)?"点击收起":"点击展开"),1)],40,D),e.value.includes(n)?(x(),d("div",{key:0,class:"guide-body",innerHTML:o.html},null,8,L)):v("",!0)],10,A))),128))])]))}}),M=p(S,[["__scopeId","data-v-9a5f81af"]]);export{M as default};
