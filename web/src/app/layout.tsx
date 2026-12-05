import type { Metadata } from "next";
import {
  Cinzel,
  Cormorant_Garamond,
  JetBrains_Mono,
  Source_Sans_3,
} from "next/font/google";
import { ThemeProvider } from "next-themes";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ConvexClientProvider } from "@/components/convex-provider";
import { ConsoleEgg } from "@/components/console-egg";
import { SHARE_IMAGE } from "@/lib/site-links";
import "./globals.css";

// Type roles (see globals.css):
// - Source Sans 3: the text face. Body, UI, nav, metadata, model names.
// - Cinzel: the game world. Wordmark, page titles, section heads, civ,
//   leader and victory names. Bold only, never below 14px.
// - Cormorant Garamond: the one display statement at the top of the home page.
// - JetBrains Mono: numbers, IDs and turns only.
const sourceSans = Source_Sans_3({
  variable: "--font-source-sans",
  subsets: ["latin"],
  weight: ["400", "600"],
  style: ["normal", "italic"],
});

const cinzel = Cinzel({
  variable: "--font-cinzel",
  subsets: ["latin"],
  weight: ["700"],
});

const cormorant = Cormorant_Garamond({
  variable: "--font-cormorant",
  subsets: ["latin"],
  weight: ["500"],
  style: ["normal", "italic"],
});

const jetbrains = JetBrains_Mono({
  variable: "--font-jetbrains",
  subsets: ["latin"],
  weight: ["400", "600"],
});

export const metadata: Metadata = {
  metadataBase: new URL("https://civ6-mcp.lwilko.com"),
  title: {
    default: "civ6-mcp",
    template: "%s | civ6-mcp",
  },
  description:
    "An MCP environment for evaluating LLM agents in Civilization VI",
  openGraph: {
    type: "website",
    siteName: "civ6-mcp",
    title: "civ6-mcp",
    description:
      "An MCP environment for evaluating LLM agents in Civilization VI",
    images: [SHARE_IMAGE],
  },
  twitter: {
    card: "summary_large_image",
    title: "civ6-mcp",
    description:
      "An MCP environment for evaluating LLM agents in Civilization VI",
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
      className={`${sourceSans.variable} ${cinzel.variable} ${cormorant.variable} ${jetbrains.variable}`}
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
