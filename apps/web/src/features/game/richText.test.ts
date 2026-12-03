import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { renderInline } from "./richText";

const html = (text: string) => renderToStaticMarkup(createElement("p", null, ...renderInline(text)));

describe("renderInline", () => {
  it("turns markdown emphasis in story text into bold and italic", () => {
    expect(html("她记住了**一件事**：门后有人。")).toBe("<p>她记住了<strong>一件事</strong>：门后有人。</p>");
    expect(html("__务必当心__，*他低声说*。")).toBe("<p><strong>务必当心</strong>，<em>他低声说</em>。</p>");
    expect(html("**先找到*钥匙*再说**")).toBe("<p><strong>先找到<em>钥匙</em>再说</strong></p>");
  });

  it("leaves unmatched or spaced markers as typed", () => {
    expect(html("价格 5 * 3 = 15，**没有收尾")).toBe("<p>价格 5 * 3 = 15，**没有收尾</p>");
    expect(html("普通的一句话。")).toBe("<p>普通的一句话。</p>");
  });

  it("never lets story text become markup", () => {
    expect(html("**<b>危险</b>**")).toBe("<p><strong>&lt;b&gt;危险&lt;/b&gt;</strong></p>");
  });
});
