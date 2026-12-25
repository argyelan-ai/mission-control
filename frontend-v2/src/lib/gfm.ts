import remarkGfm, { type Options } from "remark-gfm";

/**
 * GitHub's markdown, except that one tilde is only a tilde. Models write "~50 fps"
 * for "about", and two of those in a paragraph would strike out all between them.
 */
export const GFM: [typeof remarkGfm, Options] = [remarkGfm, { singleTilde: false }];
