/** @type {import('next').NextConfig} */
const backend = process.env.NEXT_PUBLIC_BACKEND_HTTP || "http://127.0.0.1:8765";

const nextConfig = {
  reactStrictMode: true,
  async rewrites() {
    return [
      { source: "/api/:path*", destination: `${backend}/:path*` },
    ];
  },
};

module.exports = nextConfig;
