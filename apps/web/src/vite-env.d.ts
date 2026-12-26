/// <reference types="vite/client" />

interface Window {
  /** Written at container start from the environment (public/config.js). */
  __SECUREDOX_CONFIG__?: { apiBaseUrl?: string };
}

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly NEXT_PUBLIC_API_BASE_URL?: string;
}
