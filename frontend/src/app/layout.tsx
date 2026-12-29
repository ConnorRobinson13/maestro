import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Maestro — Operator Console",
  description: "Operator console for the Maestro per-Module agent layer.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      className="h-full antialiased"
    >
      <body className="min-h-full flex flex-col">{children}</body>
    </html>
  );
}
