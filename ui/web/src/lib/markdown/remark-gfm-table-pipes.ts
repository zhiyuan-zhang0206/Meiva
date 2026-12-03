// meiva:link ui/web/src/docs/frontend-components/markdown-safe-content.md

import type {} from "micromark-extension-gfm-table";
import type {
  Code,
  Construct,
  Effects,
  Extension as MicromarkExtension,
  Resolver,
  State,
  TokenizeContext,
} from "micromark-util-types";
import type {} from "remark-parse";
import type { Processor } from "unified";

import { carriesProseOutsideText, isValidSingleDollarMath } from "./latex-math-guard";

const CODE_SPACE = 32;
const CODE_DOLLAR = 36;
const CODE_OPEN_PAREN = 40;
const CODE_CLOSE_PAREN = 41;
const CODE_DASH = 45;
const CODE_ZERO = 48;
const CODE_NINE = 57;
const CODE_COLON = 58;
const CODE_UPPER_A = 65;
const CODE_UPPER_Z = 90;
const CODE_BACKSLASH = 92;
const CODE_BACKTICK = 96;
const CODE_LOWER_A = 97;
const CODE_LOWER_Z = 122;
const CODE_PIPE = 124;

const TRAILING_UNCLOSED_WRAPPER = /(?:^|[^\\])(?:[([{=]|\s[*_~])$/;
const TRAILING_UNMATCHED_PIPE = /^[^|\\]+\|$/;

function isLineEnding(code: Code): boolean {
  return code !== null && code < -2;
}

function isSpace(code: Code): boolean {
  return code === -2 || code === -1 || code === CODE_SPACE;
}

function isLineEndingOrSpace(code: Code): boolean {
  return code !== null && (code < 0 || code === CODE_SPACE);
}

function isAsciiDigit(code: Code): boolean {
  return code !== null && code >= CODE_ZERO && code <= CODE_NINE;
}

function isAsciiAlphanumeric(code: Code): boolean {
  if (code === null) return false;
  return (
    (code >= CODE_ZERO && code <= CODE_NINE) ||
    (code >= CODE_UPPER_A && code <= CODE_UPPER_Z) ||
    (code >= CODE_LOWER_A && code <= CODE_LOWER_Z)
  );
}

function appendCode(raw: string, code: number): string {
  if (code === -2) return `${raw}\t`;
  if (code < 0) return raw;
  return raw + String.fromCharCode(code);
}

function hasUnescapedPipe(raw: string): boolean {
  for (let index = 0; index < raw.length; index += 1) {
    if (raw[index] === "\\") {
      index += 1;
      continue;
    }
    if (raw[index] === "|") return true;
  }
  return false;
}

function isValidTableInlineDollarMath(raw: string, nextCode: Code): boolean {
  if (!isValidSingleDollarMath(raw)) return false;
  if (!hasUnescapedPipe(raw)) return true;
  if (isAsciiAlphanumeric(nextCode)) return false;
  if (TRAILING_UNCLOSED_WRAPPER.test(raw)) return false;
  if (TRAILING_UNMATCHED_PIPE.test(raw)) return false;
  return true;
}

function consumeSpaces(
  effects: Effects,
  next: State,
  type: "linePrefix" | "whitespace",
  max?: number,
): State {
  let count = 0;
  const step: State = (code) => {
    if (isSpace(code) && (max === undefined || count < max)) {
      if (count === 0) effects.enter(type);
      count += 1;
      effects.consume(code);
      return step;
    }
    if (count > 0) effects.exit(type);
    return next(code);
  };
  return step;
}

const codeSpanInRow: Construct = {
  partial: true,
  tokenize(effects, ok, nok) {
    let openSize = 0;
    let closeSize = 0;

    const open: State = (code) => {
      if (code === CODE_BACKTICK) {
        openSize += 1;
        effects.consume(code);
        return open;
      }
      return inside(code);
    };

    const inside: State = (code) => {
      if (code === null || isLineEnding(code)) {
        return nok(code);
      }
      if (code === CODE_BACKTICK) {
        closeSize = 0;
        return close(code);
      }
      effects.consume(code);
      return inside;
    };

    const close: State = (code) => {
      if (code === CODE_BACKTICK) {
        closeSize += 1;
        effects.consume(code);
        return close;
      }
      if (closeSize === openSize) {
        return ok(code);
      }
      return inside(code);
    };

    return open;
  },
};

const mathDollarSpanInRow: Construct = {
  partial: true,
  tokenize(effects, ok, nok) {
    let raw = "";
    let prevSpace = false;
    let escaped = false;

    const start: State = (code) => {
      effects.consume(code);
      return afterFirstDollar;
    };

    const afterFirstDollar: State = (code) => {
      if (code === null || isLineEnding(code)) {
        return nok(code);
      }
      if (code === CODE_DOLLAR) {
        effects.consume(code);
        return doubleInside;
      }
      if (isSpace(code)) {
        return nok(code);
      }
      return singleInside(code);
    };

    const singleInside: State = (code) => {
      if (code === null || isLineEnding(code)) {
        return nok(code);
      }
      if (escaped) {
        escaped = false;
        prevSpace = isSpace(code);
        raw = appendCode(raw, code);
        effects.consume(code);
        return singleInside;
      }
      if (code === CODE_BACKSLASH) {
        escaped = true;
        prevSpace = false;
        raw += "\\";
        effects.consume(code);
        return singleInside;
      }
      if (code === CODE_DOLLAR) {
        if (prevSpace) return nok(code);
        effects.consume(code);
        return afterSingleClose;
      }
      prevSpace = isSpace(code);
      raw = appendCode(raw, code);
      effects.consume(code);
      return singleInside;
    };

    const afterSingleClose: State = (code) => {
      if (code === CODE_DOLLAR || isAsciiDigit(code)) {
        return nok(code);
      }
      if (!isValidTableInlineDollarMath(raw, code)) {
        return nok(code);
      }
      return ok(code);
    };

    const doubleInside: State = (code) => {
      if (code === null || isLineEnding(code)) {
        return nok(code);
      }
      if (escaped) {
        escaped = false;
        raw = appendCode(raw, code);
        effects.consume(code);
        return doubleInside;
      }
      if (code === CODE_BACKSLASH) {
        escaped = true;
        raw += "\\";
        effects.consume(code);
        return doubleInside;
      }
      if (code === CODE_DOLLAR) {
        effects.consume(code);
        return doubleClose;
      }
      raw = appendCode(raw, code);
      effects.consume(code);
      return doubleInside;
    };

    const doubleClose: State = (code) => {
      if (code === CODE_DOLLAR) {
        effects.consume(code);
        return afterDoubleClose;
      }
      raw += "$";
      return doubleInside(code);
    };

    const afterDoubleClose: State = (code) => {
      if (raw.trim().length === 0 || carriesProseOutsideText(raw)) {
        return nok(code);
      }
      if (hasUnescapedPipe(raw) && isAsciiDigit(code)) {
        return nok(code);
      }
      return ok(code);
    };

    return start;
  },
};

const escapedLatexParenSpanInRow: Construct = {
  partial: true,
  tokenize(effects, ok, nok) {
    let raw = "";
    let escaped = false;

    const start: State = (code) => {
      effects.consume(code);
      return openParen;
    };

    const openParen: State = (code) => {
      if (code !== CODE_OPEN_PAREN) return nok(code);
      effects.consume(code);
      return inside;
    };

    const inside: State = (code) => {
      if (code === null || isLineEnding(code)) {
        return nok(code);
      }
      if (escaped) {
        escaped = false;
        if (code === CODE_CLOSE_PAREN) {
          if (raw.trim().length === 0 || carriesProseOutsideText(raw)) {
            return nok(code);
          }
          effects.consume(code);
          return ok;
        }
        raw = appendCode(`${raw}\\`, code);
        effects.consume(code);
        return inside;
      }
      if (code === CODE_BACKSLASH) {
        escaped = true;
        effects.consume(code);
        return inside;
      }
      raw = appendCode(raw, code);
      effects.consume(code);
      return inside;
    };

    return start;
  },
};

function maxDelimiterIndent(context: TokenizeContext): number | undefined {
  const disabled = context.parser.constructs.disable;
  return disabled.null?.includes("codeIndented") ? undefined : 3;
}

function tokenizeTable(
  this: TokenizeContext,
  effects: Effects,
  ok: State,
  nok: State,
): State {
  let size = 0;
  let sizeB = 0;
  let seen = false;

  const createRowData = (onBreak: State): State => {
    let prevWasEscaped = false;

    const data: State = (code) => {
      if (code === null || code === CODE_PIPE || isLineEndingOrSpace(code)) {
        prevWasEscaped = false;
        effects.exit("data");
        return onBreak(code);
      }
      if (code === CODE_BACKTICK) {
        prevWasEscaped = false;
        return effects.attempt(codeSpanInRow, data, literalBacktickRun)(code);
      }
      if (code === CODE_DOLLAR) {
        const prev = this.previous;
        const escaped = prevWasEscaped;
        prevWasEscaped = false;
        if (escaped || (prev !== CODE_DOLLAR && !isAsciiAlphanumeric(prev))) {
          return effects.attempt(mathDollarSpanInRow, data, literalDollarRun)(code);
        }
        effects.consume(code);
        return data;
      }
      if (code === CODE_BACKSLASH) {
        prevWasEscaped = false;
        return effects.attempt(escapedLatexParenSpanInRow, data, startEscape)(code);
      }
      prevWasEscaped = false;
      effects.consume(code);
      return data;
    };

    const literalBacktickRun: State = (code) => {
      if (code === CODE_BACKTICK) {
        effects.consume(code);
        return literalBacktickRun;
      }
      return data(code);
    };

    const literalDollarRun: State = (code) => {
      if (code === CODE_DOLLAR) {
        effects.consume(code);
        return literalDollarRun;
      }
      return data(code);
    };

    const startEscape: State = (code) => {
      effects.consume(code);
      return escape;
    };

    const escape: State = (code) => {
      if (
        code === CODE_BACKSLASH ||
        code === CODE_PIPE ||
        code === CODE_BACKTICK ||
        code === CODE_DOLLAR
      ) {
        effects.consume(code);
        prevWasEscaped = true;
        return data;
      }
      return data(code);
    };

    return data;
  };

  const start: State = (code) => {
    let index = this.events.length - 1;
    while (index > -1) {
      const { type } = this.events[index][1];
      if (type === "lineEnding" || type === "linePrefix") {
        index -= 1;
      } else {
        break;
      }
    }
    const tail = index > -1 ? this.events[index][1].type : null;
    const next = tail === "tableHead" || tail === "tableRow" ? bodyRowStart : headRowBefore;

    if (next === bodyRowStart && this.parser.lazy[this.now().line]) {
      return nok(code);
    }
    return next(code);
  };

  const headRowBefore: State = (code) => {
    effects.enter("tableHead");
    effects.enter("tableRow");
    return headRowStart(code);
  };

  const headRowStart: State = (code) => {
    if (code === CODE_PIPE) {
      return headRowBreak(code);
    }
    seen = true;
    sizeB += 1;
    return headRowBreak(code);
  };

  const headRowBreak: State = (code) => {
    if (code === null) {
      return nok(code);
    }
    if (isLineEnding(code)) {
      if (sizeB > 1) {
        sizeB = 0;
        this.interrupt = true;
        effects.exit("tableRow");
        effects.enter("lineEnding");
        effects.consume(code);
        effects.exit("lineEnding");
        return headDelimiterStart;
      }
      return nok(code);
    }
    if (isSpace(code)) {
      return consumeSpaces(effects, headRowBreak, "whitespace")(code);
    }
    sizeB += 1;
    if (seen) {
      seen = false;
      size += 1;
    }
    if (code === CODE_PIPE) {
      effects.enter("tableCellDivider");
      effects.consume(code);
      effects.exit("tableCellDivider");
      seen = true;
      return headRowBreak;
    }
    effects.enter("data");
    return headRowData(code);
  };

  const headRowData = createRowData(headRowBreak);

  const headDelimiterStart: State = (code) => {
    this.interrupt = false;
    if (this.parser.lazy[this.now().line]) {
      return nok(code);
    }
    effects.enter("tableDelimiterRow");
    seen = false;
    if (isSpace(code)) {
      return consumeSpaces(effects, headDelimiterBefore, "linePrefix", maxDelimiterIndent(this))(
        code,
      );
    }
    return headDelimiterBefore(code);
  };

  const headDelimiterBefore: State = (code) => {
    if (code === CODE_DASH || code === CODE_COLON) {
      return headDelimiterValueBefore(code);
    }
    if (code === CODE_PIPE) {
      seen = true;
      effects.enter("tableCellDivider");
      effects.consume(code);
      effects.exit("tableCellDivider");
      return headDelimiterCellBefore;
    }
    return nok(code);
  };

  const headDelimiterCellBefore: State = (code) => {
    if (isSpace(code)) {
      return consumeSpaces(effects, headDelimiterValueBefore, "whitespace")(code);
    }
    return headDelimiterValueBefore(code);
  };

  const headDelimiterValueBefore: State = (code) => {
    if (code === CODE_COLON) {
      sizeB += 1;
      seen = true;
      effects.enter("tableDelimiterMarker");
      effects.consume(code);
      effects.exit("tableDelimiterMarker");
      return headDelimiterLeftAlignmentAfter;
    }
    if (code === CODE_DASH) {
      sizeB += 1;
      return headDelimiterLeftAlignmentAfter(code);
    }
    if (code === null || isLineEnding(code)) {
      return headDelimiterCellAfter(code);
    }
    return nok(code);
  };

  const headDelimiterLeftAlignmentAfter: State = (code) => {
    if (code === CODE_DASH) {
      effects.enter("tableDelimiterFiller");
      return headDelimiterFiller(code);
    }
    return nok(code);
  };

  const headDelimiterFiller: State = (code) => {
    if (code === CODE_DASH) {
      effects.consume(code);
      return headDelimiterFiller;
    }
    if (code === CODE_COLON) {
      seen = true;
      effects.exit("tableDelimiterFiller");
      effects.enter("tableDelimiterMarker");
      effects.consume(code);
      effects.exit("tableDelimiterMarker");
      return headDelimiterRightAlignmentAfter;
    }
    effects.exit("tableDelimiterFiller");
    return headDelimiterRightAlignmentAfter(code);
  };

  const headDelimiterRightAlignmentAfter: State = (code) => {
    if (isSpace(code)) {
      return consumeSpaces(effects, headDelimiterCellAfter, "whitespace")(code);
    }
    return headDelimiterCellAfter(code);
  };

  const headDelimiterCellAfter: State = (code) => {
    if (code === CODE_PIPE) {
      return headDelimiterBefore(code);
    }
    if (code === null || isLineEnding(code)) {
      if (!seen || size !== sizeB) {
        return nok(code);
      }
      effects.exit("tableDelimiterRow");
      effects.exit("tableHead");
      return ok(code);
    }
    return nok(code);
  };

  const bodyRowStart: State = (code) => {
    effects.enter("tableRow");
    return bodyRowBreak(code);
  };

  const bodyRowBreak: State = (code) => {
    if (code === CODE_PIPE) {
      effects.enter("tableCellDivider");
      effects.consume(code);
      effects.exit("tableCellDivider");
      return bodyRowBreak;
    }
    if (code === null || isLineEnding(code)) {
      effects.exit("tableRow");
      return ok(code);
    }
    if (isSpace(code)) {
      return consumeSpaces(effects, bodyRowBreak, "whitespace")(code);
    }
    effects.enter("data");
    return bodyRowData(code);
  };

  const bodyRowData = createRowData(bodyRowBreak);

  return start;
}

function findGfmTableResolver(extensions: MicromarkExtension[]): Resolver | undefined {
  for (const extension of extensions) {
    const flowNull = extension.flow?.null;
    if (flowNull == null) continue;
    const constructs = Array.isArray(flowNull) ? flowNull : [flowNull];
    for (const construct of constructs) {
      if (construct.name === "table" && construct.resolveAll !== undefined) {
        return construct.resolveAll;
      }
    }
  }
  return undefined;
}

export default function remarkGfmTablePipes(this: Processor): undefined {
  const data = this.data();
  const micromarkExtensions = (data.micromarkExtensions ??= []);
  const resolveAll = findGfmTableResolver(micromarkExtensions);
  if (resolveAll === undefined) return;
  micromarkExtensions.push({
    disable: {
      null: ["table"],
    },
    flow: {
      null: {
        name: "gfmTableSpanPipes",
        tokenize: tokenizeTable,
        resolveAll,
      },
    },
  });
}
