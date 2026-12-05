import type { Metadata } from "next";
import { Albert_Sans, Cinzel, Geist_Mono, Lora } from "next/font/google";
import { ThemeProvider } from "next-themes";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ConvexClientProvider } from "@/components/convex-provider";
import { ConsoleEgg } from "@/components/console-egg";
import { SHARE_IMAGE } from "@/lib/site-links";
import "./globals.css";

// Type roles (see globals.css):
// - Albert Sans: the text face. Body, UI, nav, labels, model, civ and leader names.
// - Lora: every heading, in sentence case, plus quotations from the diary.
// - Geist Mono: code, tool calls and tabular numbers. Never inside a sentence.
// - Cinzel: the wordmark only.
// Lora, Albert Sans and Geist Mono are variable fonts, so every weight is real.
const albert = Albert_Sans({
  variable: "--font-albert",
  subsets: ["latin"],
});

const lora = Lora({
  variable: "--font-lora",
  subsets: ["latin"],
  style: ["normal", "italic"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

const cinzel = Cinzel({
  variable: "--font-cinzel",
  subsets: ["latin"],
  weight: ["700"],
});

export const metadata: Metadata = {
  metadataBase: new URL("https://civ6-mcp.lwilko.com"),
  title: {
    default: "civ6-mcp · LLM agents playing Civilization VI",
    template: "%s · civ6-mcp",
  },
  description:
    "An MCP server that lets LLM agents play Civilization VI.",
  // The site has its own dark theme. This tells the Dark Reader extension to
  // leave the page alone instead of recolouring it (and rewriting the markup
  // before React hydrates, which shows up as a hydration error in dev).
  other: { "darkreader-lock": "true" },
  openGraph: {
    type: "website",
    siteName: "civ6-mcp",
    title: "civ6-mcp",
    description:
      "An MCP server that lets LLM agents play Civilization VI.",
    images: [SHARE_IMAGE],
  },
  twitter: {
    card: "summary_large_image",
    title: "civ6-mcp",
    description:
      "An MCP server that lets LLM agents play Civilization VI.",
    images: [SHARE_IMAGE],
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    // The font variables sit on <html>, where --font-sans is resolved for the
    // whole page. On <body> they came too late and the OS font was used.
    <html
      lang="en"
      suppressHydrationWarning
      className={`${albert.variable} ${lora.variable} ${geistMono.variable} ${cinzel.variable}`}
    >
      <body className="antialiased">
        <ConvexClientProvider>
          <ThemeProvider
            attribute="class"
            defaultTheme="light"
            enableSystem={false}
          >
            <TooltipProvider>
              <ConsoleEgg />
              {children}
            </TooltipProvider>
          </ThemeProvider>
        </ConvexClientProvider>
      </body>
    </html>
  );
}
