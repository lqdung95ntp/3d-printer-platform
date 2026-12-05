import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import LanguageDetector from 'i18next-browser-languagedetector';

// Bundle only English statically as the universal fallback; every other locale
// is code-split into its own chunk and loaded on demand (~2.5 MB raw JS saved
// on initial load).
import en from './locales/en';

type LocaleModule = { default: Record<string, unknown> };

const localeLoaders: Record<string, () => Promise<LocaleModule>> = {
  vi: () => import('./locales/vi'),
  de: () => import('./locales/de'),
  es: () => import('./locales/es'),
  fr: () => import('./locales/fr'),
  ja: () => import('./locales/ja'),
  it: () => import('./locales/it'),
  'pt-BR': () => import('./locales/pt-BR'),
  'zh-CN': () => import('./locales/zh-CN'),
  'zh-TW': () => import('./locales/zh-TW'),
};

const SUPPORTED_LANGUAGES = ['vi', 'en', 'de', 'es', 'fr', 'ja', 'it', 'pt-BR', 'zh-CN', 'zh-TW'] as const;
const inFlightLoads = new Map<string, Promise<void>>();

function resolveLocaleCode(lng: string | undefined): string | null {
  if (!lng) return null;
  if (lng === 'en' || lng in localeLoaders) return lng;
  const base = lng.split('-')[0];
  if (base === 'en' || base in localeLoaders) return base;
  return null;
}

/**
 * Ensure a locale's translation bundle is downloaded and registered in i18next.
 * Safe to call repeatedly; concurrent calls for the same locale share one fetch.
 */
export async function ensureLocaleLoaded(lng: string | undefined): Promise<void> {
  const code = resolveLocaleCode(lng);
  if (!code || code === 'en' || i18n.hasResourceBundle(code, 'translation')) {
    return;
  }
  const loader = localeLoaders[code];
  if (!loader) return;

  let pending = inFlightLoads.get(code);
  if (!pending) {
    pending = loader()
      .then((mod) => {
        i18n.addResourceBundle(code, 'translation', mod.default, true, true);
      })
      .finally(() => {
        inFlightLoads.delete(code);
      });
    inFlightLoads.set(code, pending);
  }
  await pending;
}

const resources = {
  en: { translation: en },
};

i18n
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources,
    partialBundledLanguages: true,
    fallbackLng: {
      vi: ['en'],
      default: ['vi', 'en'],
    },
    supportedLngs: [...SUPPORTED_LANGUAGES],

    detection: {
      // Order of detection methods
      order: ['localStorage'],
      // Key to use in localStorage
      lookupLocalStorage: 'bambutrack_language',
      // Cache user language
      caches: ['localStorage'],
    },

    interpolation: {
      escapeValue: false, // React already escapes
    },

    react: {
      useSuspense: false,
    },
  });

// Wrap changeLanguage so every caller (Layout, SettingsPage, tests) loads the
// target locale chunk BEFORE switching — preventing any flash of fallback text.
let explicitLanguageChange = false;
const originalChangeLanguage = i18n.changeLanguage.bind(i18n);
i18n.changeLanguage = ((lng?: string, callback?: Parameters<typeof i18n.changeLanguage>[1]) => {
  explicitLanguageChange = true;
  const code = resolveLocaleCode(lng);
  if (!code || code === 'en' || i18n.hasResourceBundle(code, 'translation')) {
    return originalChangeLanguage(lng, callback);
  }
  return ensureLocaleLoaded(code).then(() => originalChangeLanguage(lng, callback));
}) as typeof i18n.changeLanguage;

// Preload the active/default language on app startup so main.tsx can render
// immediately in the user's chosen language without a single frame of English flash.
const initialLanguage = (() => {
  try {
    return (
      i18n.resolvedLanguage ||
      i18n.language ||
      (typeof window !== 'undefined' ? window.localStorage.getItem('bambutrack_language') : null) ||
      'vi'
    );
  } catch {
    return 'vi';
  }
})();

export const i18nReady: Promise<void> = ensureLocaleLoaded(initialLanguage)
  .then(() => {
    if (explicitLanguageChange) return;
    const code = resolveLocaleCode(initialLanguage);
    if (code && code !== 'en' && i18n.language !== code) {
      return originalChangeLanguage(code).then(() => undefined);
    }
  })
  .catch(() => {
    // Fallback to bundled English if offline/chunk load fails
  });

export default i18n;

// Helper to get available languages
export const availableLanguages = [
  { code: 'vi', name: 'Vietnamese', nativeName: 'Tiếng Việt' },
  { code: 'en', name: 'English', nativeName: 'English' },
  { code: 'de', name: 'German', nativeName: 'Deutsch' },
  { code: 'es', name: 'Spanish', nativeName: 'Español' },
  { code: 'fr', name: 'French', nativeName: 'Français' },
  { code: 'ja', name: 'Japanese', nativeName: '日本語' },
  { code: 'it', name: 'Italian', nativeName: 'Italiano' },
  { code: 'pt-BR', name: 'Portuguese (Brazil)', nativeName: 'Português (Brasil)' },
  { code: 'zh-CN', name: 'Chinese (Simplified)', nativeName: '简体中文' },
  { code: 'zh-TW', name: 'Chinese (Traditional)', nativeName: '繁體中文' },
];
