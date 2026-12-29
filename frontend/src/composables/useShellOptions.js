import { computed, ref, watch } from 'vue'
import api from '../services/api'
import { useAuthStore } from '../stores/auth'
import bashIcon from '../assets/shell-icons/gnubash.svg'
import zshIcon from '../assets/shell-icons/zsh.svg'
import fishIcon from '../assets/shell-icons/fishshell.svg'
import nuIcon from '../assets/shell-icons/nushell.svg'
import terminalIcon from '../assets/shell-icons/terminal.svg'

const icons = { bash: bashIcon, zsh: zshIcon, fish: fishIcon, nu: nuIcon }
const labels = { bash: 'Bash', zsh: 'Zsh', fish: 'Fish', nu: 'Nushell', sh: 'SH',
  dash: 'Dash', ksh: 'Ksh', csh: 'Csh', tcsh: 'Tcsh' }

function option(path, label) {
  const name = path.split('/').pop()
  return { name, value: path, label: label || labels[name] || name, icon: icons[name] || terminalIcon }
}

export function useShellOptions(visible, username) {
  const auth = useAuthStore()
  const available = ref([])
  // Keep explicit choices (including an inherited split shell) separate from
  // the automatic highlight. PAM resolves the default again at login.
  const selectedShell = ref('')
  const shells = computed(() => {
    const choices = available.value
    if (!selectedShell.value || choices.some((s) => s.value === selectedShell.value)) return choices
    const selected = option(selectedShell.value)
    const alias = choices.find((s) => s.name === selected.name)
    return alias ? choices.map((s) => s === alias ? selected : s) : [...choices, selected]
  })
  const activeShell = computed(() => selectedShell.value || shells.value[0]?.value)

  watch([visible, () => username.value.trim()], ([open, name], [wasOpen], onCleanup) => {
    if (!open) return
    const controller = new AbortController()
    async function load() {
      try {
        const { data } = await api.get('/api/sessions/shells', {
          params: name ? { local_user: name } : {},
          signal: controller.signal
        })
        if (controller.signal.aborted) return
        // Preserve the server's ordering and include custom login shells.
        available.value = data.filter((s) => s.is_default || Object.hasOwn(labels, s.name))
          .map((s) => option(s.path, s.label))
      } catch {
        if (controller.signal.aborted) return
        if (!available.value.length) available.value = [option(auth.user?.login_shell || '/bin/sh')]
      }
    }
    const timer = wasOpen && name ? setTimeout(load, 200) : null
    if (!timer) load()
    onCleanup(() => {
      clearTimeout(timer)
      controller.abort()
    })
  })

  return { shells, selectedShell, activeShell }
}
