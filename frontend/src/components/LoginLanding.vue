<script setup>
import { ArrowRight, FileSearch, FileText, LoaderCircle, LogIn, Moon, ScanLine, ShieldCheck, Sun } from 'lucide-vue-next'

defineProps({
  loading: { type: Boolean, default: false },
  error: { type: String, default: '' },
  theme: { type: String, default: 'light' },
})
defineEmits(['sign-in', 'toggle-theme'])
</script>

<template>
  <main class="login-page">
    <a class="skip-link" href="#login-entry-title">跳到登录入口</a>
    <header class="login-header">
      <div class="login-brand"><img class="login-mark" src="/invoice-intelligence.png" alt="" width="40" height="40" /><span><strong>发票智能中枢</strong><small>Invoice Intelligence</small></span></div>
      <button class="login-theme" type="button" :aria-label="theme === 'dark' ? '切换浅色主题' : '切换深色主题'" @click="$emit('toggle-theme')"><Sun v-if="theme === 'dark'" :size="19" /><Moon v-else :size="19" /></button>
    </header>

    <section class="login-layout" aria-labelledby="login-title" data-enter>
      <div class="login-introduction">
        <span class="login-eyebrow"><span />发票提取与审核工作区</span>
        <h1 id="login-title">从发票原件，<br />到<span class="login-title-accent">有据可查。</span></h1>
        <p class="login-lead">提取字段，核对证据，确认需要审核的内容。<br class="login-desktop-break" />让每一张发票的处理，都能回到原件。</p>

      </div>

      <div class="login-product" aria-label="处理流程说明，不代表实际任务进度">
          <div class="login-product-head"><span><ScanLine :size="16" aria-hidden="true" />从原件到审核</span><span>处理流程</span></div>
          <ol class="login-process">
            <li><span class="login-process-icon"><FileText :size="20" aria-hidden="true" /></span><span><strong>上传发票原件</strong><small>图片或 PDF，保留核对依据</small></span><ArrowRight :size="16" aria-hidden="true" /></li>
            <li><span class="login-process-icon"><FileSearch :size="20" aria-hidden="true" /></span><span><strong>提取 18 个标准字段</strong><small>原件、结果与字段证据并排核对</small></span><ArrowRight :size="16" aria-hidden="true" /></li>
            <li><span class="login-process-icon"><ShieldCheck :size="20" aria-hidden="true" /></span><span><strong>人工确认与记忆准入</strong><small>审核后，符合准入条件的案例可供检索</small></span></li>
          </ol>
      </div>

      <section class="login-entry" aria-labelledby="login-entry-title" :aria-busy="loading">
        <span class="login-entry-symbol"><LogIn :size="25" aria-hidden="true" /></span>
        <span class="login-entry-eyebrow">项目工作区</span>
        <h2 id="login-entry-title" tabindex="-1">登录，继续你的工作。</h2>
        <p class="login-entry-description">使用项目账号进入发票处理与治理工作区。</p>
        <div class="login-entry-status">
          <p v-if="loading" role="status"><LoaderCircle :size="16" class="spin" aria-hidden="true" />正在确认身份并连接登录服务…</p>
          <p v-else-if="error" class="login-error" role="alert">{{ error }}</p>
          <p v-else>登录后按账号权限访问相应功能。</p>
        </div>
        <button class="login-submit" type="button" :disabled="loading" @click="$emit('sign-in')"><LoaderCircle v-if="loading" :size="18" class="spin" aria-hidden="true" /><LogIn v-else :size="18" aria-hidden="true" /><span>{{ loading ? '正在连接…' : error ? '重新登录工作区' : '使用项目账号登录' }}</span><ArrowRight v-if="!loading" :size="17" aria-hidden="true" /></button>
        <div class="login-security"><ShieldCheck :size="16" aria-hidden="true" /><span>账号认证在登录服务中完成。<br />此页面不收集你的账号密码。</span></div>
      </section>
    </section>

    <section class="login-capabilities" aria-label="工作区能力">
      <article><span>提取与核对</span><h2>字段旁边，就是原件。</h2><p>在同一工作台查看图片、字段结果与证据。</p></article>
      <article><span>人工审核</span><h2>不确定的内容，留待确认。</h2><p>证据不足或字段冲突时，进入人工审核。</p></article>
      <article><span>可信记忆</span><h2>审核经验，按规则复用。</h2><p>案例通过准入审批后，才可参与长期检索。</p></article>
    </section>
    <footer class="login-footer"><span>发票智能中枢</span><span>原件 · 字段 · 证据 · 审核</span></footer>
  </main>
</template>

<style src="../login.css"></style>
