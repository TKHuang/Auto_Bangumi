import 'axios';

declare module 'axios' {
  interface AxiosRequestConfig {
    suppressErrorMessage?: boolean;
  }
}
