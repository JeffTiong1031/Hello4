import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "godeye drone dashboard",
  description: "Live 2D view of PX4 SITL fleet in Gazebo",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
