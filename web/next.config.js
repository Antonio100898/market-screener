import { apiPaths, backendOrigin } from "./backend.js";

export default {
  agentRules: false,
  experimental: { cpus: 1 },
  async rewrites() {
    // The Next.js app reads companies through /api/v1; dashboard.json is only the Vite fallback's file.
    return apiPaths.filter((path) => path !== "/dashboard.json").map((path) => ({
      source: `${path}/:path*`,
      destination: `${backendOrigin}${path}/:path*`,
    }));
  },
};
