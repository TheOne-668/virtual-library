<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { vlApi } from '../api/client'
import { useAppStore } from '../stores/app'
import logoUrl from '../assets/logo.png'

const store = useAppStore()
const router = useRouter()
const route = useRoute()

const form = reactive({
  username: '',
  password: '',
})
const submitting = ref(false)
const errorMsg = ref('')

async function onSubmit() {
  if (!form.username.trim()) {
    errorMsg.value = '请输入用户名'
    return
  }
  submitting.value = true
  errorMsg.value = ''
  try {
    await vlApi.login(form.username.trim(), form.password)
    await store.initAuth(true)
    await store.loadDashboard()
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/'
    router.replace(redirect)
  } catch (err: any) {
    errorMsg.value = err?.message || '登录失败，请检查账号或密码'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="login-wrap">
    <div class="login-card">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:16px">
        <img class="login-logo" :src="logoUrl" alt="Virtual Library" />
        <div>
          <div style="font-size:18px;font-weight:800">Virtual Library V3</div>
          <div class="note">三空间硬隔离 · 私人虚拟影院控制台</div>
        </div>
      </div>

      <div v-if="errorMsg" class="alert-banner" style="border-color:rgba(248,113,113,.5);background:rgba(248,113,113,.12);color:#fecaca">
        {{ errorMsg }}
      </div>

      <form style="display:flex;flex-direction:column;gap:10px" @submit.prevent="onSubmit">
        <input v-model="form.username" class="input" placeholder="用户名" autocomplete="username" />
        <input v-model="form.password" type="password" class="input" placeholder="密码" autocomplete="current-password" />
        <button type="submit" class="btn" :disabled="submitting" style="margin-top:4px">
          {{ submitting ? '登录验证中…' : '登录进入 V3 控制台' }}
        </button>
      </form>

      <div style="margin-top:14px;text-align:center">
        <span class="note">Virtual Library V3.4 · 三空间硬隔离</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.login-wrap {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: radial-gradient(circle at top, rgba(91, 124, 250, 0.16), transparent 55%), var(--bg);
}
.login-card {
  width: 100%;
  max-width: 390px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 24px;
}
.login-logo {
  width: 48px;
  height: 48px;
  border-radius: 50%;
  object-fit: cover;
  box-shadow: 0 8px 24px rgba(124, 58, 237, 0.35);
  flex-shrink: 0;
}
</style>
