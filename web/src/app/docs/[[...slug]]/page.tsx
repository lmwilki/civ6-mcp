import {
  DocsBody,
  DocsDescription,
  DocsPage,
  DocsTitle,
} from "fumadocs-ui/page";
import defaultMdxComponents from "fumadocs-ui/mdx";
import { source } from "@/lib/source";
import { notFound } from "next/navigation";
import type { Metadata } from "next";
import type { MDXContent } from "mdx/types";
import type { TOCItemType } from "fumadocs-core/toc";
import { ToolCategory } from "@/components/docs/tool-category";

interface PageData {
  title?: string;
  description?: string;
  body: MDXContent;
  toc: TOCItemType[];
  structuredData: unknown;
}

const mdxComponents = {
  ...defaultMdxComponents,
  ToolCategory,
};

export default async function Page(props: {
  params: Promise<{ slug?: string[] }>;
}) {
  const { slug } = await props.params;
  const page = source.getPage(slug);
  if (!page) notFound();

  const data = page.data as unknown as PageData;
  const MDX = data.body;

  return (
    <DocsPage toc={data.toc}>
      <DocsTitle>{data.title}</DocsTitle>
      <DocsDescription>{data.description}</DocsDescription>
      <DocsBody>
        <MDX components={mdxComponents} />
      </DocsBody>
    </DocsPage>
  );
}

export function generateStaticParams() {
  return source.generateParams();
}

export async function generateMetadata(props: {
  params: Promise<{ slug?: string[] }>;
}): Promise<Metadata> {
  const { slug } = await props.params;
  const page = source.getPage(slug);
  if (!page) notFound();
  // The docs index is titled after the project, which the title template
  // already appends, so it is named for the section instead.
  const isIndex = !slug || slug.length === 0;
  return {
    title: isIndex ? "Docs" : `${page.data.title} · Docs`,
    description: page.data.description,
  };
}
