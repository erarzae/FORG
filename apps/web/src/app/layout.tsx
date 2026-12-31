import type { Metadata } from "next";
import localFont from "next/font/local";
import "./globals.css";

// Stored in the project, so neither the build nor the browser needs Google Fonts.
const jetbrainsMono = localFont({
  src: "./fonts/jetbrains-mono-latin-wght-normal.woff2",
  weight: "100 800",
  variable: "--font-jetbrains-mono",
  display: "swap",
  fallback: ["Cascadia Mono", "SFMono-Regular", "Menlo", "Consolas", "Liberation Mono", "monospace"],
});

export const metadata: Metadata = {
  title: "FORG — Software, forged forward",
  description: "Your autonomous engineering workspace.",
  icons: "/forg-logo.webp"
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en" className={jetbrainsMono.variable}>
      <body>{children}</body>
    </html>
  );
}
