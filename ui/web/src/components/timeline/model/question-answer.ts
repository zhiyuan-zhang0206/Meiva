// meiva:note
// Reads the text of a settled submission of questions back into the questions and answers. The Host
// writes that one text for the Agent and the conversation (`answer_block` and `answer_reply`), so
// stored and new answers read the same way; the shared cases pin both sides. A text that does not
// have exactly that form is null, never a guess at what the user chose.
// meiva:link base/api_contracts/harness/answer_text.py

export interface AnsweredOption {
  readonly label: string;
  readonly description: string | null;
  readonly selected: boolean;
}

export type QuestionReply =
  | { readonly kind: "skipped" }
  | { readonly kind: "text"; readonly text: string }
  | { readonly kind: "choice"; readonly options: readonly AnsweredOption[]; readonly comment: string | null };

export interface AnsweredQuestion {
  readonly id: number;
  readonly title: string;
  readonly reply: QuestionReply;
}

const SKIPPED = "Skipped by the user.";
const TEXT_PREFIX = "Answer: ";
const DESCRIPTION_SEPARATOR = " — ";
const HEADER = /(?:^|\n\n)Re: question #(\d+) "([\s\S]+?)"\n\n(?=Options:\n|Answer: |Skipped by the user\.(?:\n\n|$))/g;
const CHOICE = /^Options:\n([\s\S]+?)\n\nSelected: (none|\d+(?:, \d+)*)(?:\nComment: ([\s\S]+))?$/;
const OPTION_NUMBER = /^(\d+)\. /gm;

function parseOptions(list: string, selected: ReadonlySet<number>): AnsweredOption[] | null {
  const starts = [...list.matchAll(OPTION_NUMBER)];
  // A numbered list inside a description repeats a number, and then no line surely names an option.
  if (starts.at(0)?.index !== 0 || starts.some((start, index) => Number(start[1]) !== index + 1)) return null;
  if ([...selected].some((number) => number < 1 || number > starts.length)) return null;
  return starts.map((start, index) => {
    const end = index + 1 < starts.length ? starts[index + 1].index - 1 : list.length;
    const option = list.slice(start.index + start[0].length, end);
    const separator = option.indexOf(DESCRIPTION_SEPARATOR);
    return {
      label: separator < 0 ? option : option.slice(0, separator),
      description: separator < 0 ? null : option.slice(separator + DESCRIPTION_SEPARATOR.length),
      selected: selected.has(index + 1),
    };
  });
}

function parseReply(body: string): QuestionReply | null {
  if (body === SKIPPED) return { kind: "skipped" };
  if (body.startsWith(TEXT_PREFIX)) return { kind: "text", text: body.slice(TEXT_PREFIX.length) };
  const choice = CHOICE.exec(body);
  if (!choice) return null;
  const [, list, numbers] = choice;
  const comment = choice.at(3) ?? null;
  const options = parseOptions(list, new Set(numbers === "none" ? [] : numbers.split(", ").map(Number)));
  return options && { kind: "choice", options, comment };
}

export function parseQuestionAnswer(payload: string): AnsweredQuestion[] | null {
  const headers = [...payload.matchAll(HEADER)];
  if (headers.at(0)?.index !== 0) return null;
  const questions: AnsweredQuestion[] = [];
  for (const [index, header] of headers.entries()) {
    const end = index + 1 < headers.length ? headers[index + 1].index : payload.length;
    const reply = parseReply(payload.slice(header.index + header[0].length, end));
    if (reply === null) return null;
    questions.push({ id: Number(header[1]), title: header[2], reply });
  }
  return questions;
}
