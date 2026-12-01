import { computed, inject, onMounted, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'

export const taskWorkspaceKey = Symbol('task-workspace')

export function useTaskPage(page, report, restore = null, enabled = () => true) {
  const workspace = inject(taskWorkspaceKey, null)
  const active = ref(true)
  let restoring = false
  let generation = 0
  let lastSignature = ''
  const current = computed(() => workspace?.route.value.page === page && active.value && enabled())
  const guided = computed(() => current.value && workspace.route.value.mode === 'guided')
  const show = (...steps) => !guided.value || steps.includes(workspace.route.value.step)
  function publish() {
    if (current.value && !restoring) {
      workspace.publish(page, report())
      lastSignature = JSON.stringify(workspace.route.value.refs)
    }
  }
  function saved() {
    workspace?.clearDraft(page)
    publish()
  }
  function go(step) {
    if (!guided.value || !report().available?.includes(step)) return
    publish()
    workspace.navigate({ ...workspace.route.value, step })
  }
  onMounted(() => {
    if (!workspace) return
    watch(() => current.value ? JSON.stringify(workspace.route.value.refs) : '', async () => {
      if (!current.value) return
      const refs = { ...workspace.route.value.refs }
      const signature = JSON.stringify(refs)
      if (signature === lastSignature) { publish(); return }
      const request = ++generation
      restoring = true
      try {
        if (restore && Object.keys(refs).length) await restore(refs)
        lastSignature = signature
      } catch {
        if (request === generation && current.value) workspace.publish(page, { ...report(), refs, blocked: '任务状态暂未读取，请在当前页面重新查询。' })
      } finally {
        if (request === generation && current.value) { restoring = false; publish() }
      }
    }, { immediate: true, flush: 'post' })
    watch(() => report(), publish, { deep: true, flush: 'post' })
  })
  onActivated(() => { active.value = true })
  onDeactivated(() => { active.value = false; generation++; restoring = false })
  onBeforeUnmount(() => { active.value = false; generation++ })
  return { guided, show, saved, go, step: computed(() => workspace?.route.value.step || ''),
    changeObject: action => workspace ? workspace.changeObject(page, action) : action(),
    refs: computed(() => workspace?.route.value.refs || {}), publish }
}
