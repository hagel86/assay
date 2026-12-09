import { slugify } from "./slug";

describe("slugify", () => {
  it("joins lower case words with single dashes", () => {
    expect(slugify("Hello World")).toBe("hello-world");
  });

  it("collapses runs of spaces into one dash", () => {
    expect(slugify("Multiple   Spaces")).toBe("multiple-spaces");
  });

  it("keeps hyphens between words", () => {
    expect(slugify("Already-Kebab")).toBe("already-kebab");
  });

  it("lower cases upper case words", () => {
    expect(slugify("CAPS Lock On")).toBe("caps-lock-on");
  });

  it("trims the dash left by a trailing punctuation mark", () => {
    expect(slugify("Bang!")).toBe("bang");
  });

  it("trims the dash left by trailing punctuation between words", () => {
    expect(slugify("Hello -- World!")).toBe("hello-world");
  });
});
