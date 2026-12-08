import { readonly, ref } from 'vue';

const storageKey = 'sr.ui-theme.v1';
const defaultTheme = 'verdant';

export const uiThemeOptions = [
  { value: defaultTheme, label: '草色帘青', default: true, swatch: ['#173F3B', '#ACC7BE', '#F5F8F6'] },
  { value: 'celadon', label: '宋瓷天青', swatch: ['#23332F', '#78A091', '#F7F5ED'] },
  { value: 'dunhuang', label: '敦煌岩彩', swatch: ['#214843', '#864D37', '#E8DFD2'] },
  { value: 'indigo', label: '徽墨青黛', swatch: ['#22262E', '#456477', '#E8EBED'] },
] as const;

type UiTheme = typeof uiThemeOptions[number]['value'];

function readUiTheme(): UiTheme {
  try {
    const saved = localStorage.getItem(storageKey);
    return uiThemeOptions.find(option => option.value === saved)?.value ?? defaultTheme;
  } catch {
    return defaultTheme;
  }
}

const selectedTheme = ref(readUiTheme());
export const uiTheme = readonly(selectedTheme);

export function applyUiTheme() {
  document.documentElement.dataset.uiTheme = selectedTheme.value;
}

export function setUiTheme(theme: UiTheme): boolean {
  if (theme === selectedTheme.value) return false;
  selectedTheme.value = theme;
  applyUiTheme();
  try {
    localStorage.setItem(storageKey, theme);
    return true;
  } catch {
    // 本次会话仍使用当前选择。
    return false;
  }
}
