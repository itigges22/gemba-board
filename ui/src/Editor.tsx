// The text editor of the Code page: CodeMirror with line numbers, colours for the language of the file, search
// (Ctrl+F or Cmd+F) and undo. The colours come from the theme of the board, so the editor follows light and dark.
import { useEffect, useRef } from "react";
import { basicSetup, EditorView } from "codemirror";
import { indentWithTab } from "@codemirror/commands";
import { HighlightStyle, LanguageDescription, syntaxHighlighting } from "@codemirror/language";
import { languages } from "@codemirror/language-data";
import { unifiedMergeView } from "@codemirror/merge";
import { Compartment, EditorState } from "@codemirror/state";
import { keymap } from "@codemirror/view";
import { tags } from "@lezer/highlight";
import { token } from "@atlaskit/tokens";

const look = EditorView.theme({
  "&": { height: "100%", fontSize: "0.85rem", color: token("color.text"), background: token("elevation.surface") },
  "&.cm-focused": { outline: "none" },
  ".cm-scroller": { fontFamily: token("font.family.code"), lineHeight: "1.5" },
  ".cm-gutters": { background: token("elevation.surface.sunken"), color: token("color.text.subtlest"), border: "none" },
  ".cm-activeLine, .cm-activeLineGutter": { background: token("color.background.neutral.subtle.hovered") },
  ".cm-cursor": { borderLeftColor: token("color.text") },
  "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground": { background: token("color.background.selected.hovered") },
  ".cm-panels": { background: token("elevation.surface.sunken"), color: token("color.text") },
  ".cm-changedLine": { background: token("color.background.success") },
  ".cm-deletedChunk": { background: token("color.background.danger") },
  ".cm-collapsedLines": { background: token("elevation.surface.sunken"), color: token("color.text.subtle") },
});

const colours = syntaxHighlighting(HighlightStyle.define([
  { tag: [tags.keyword, tags.operatorKeyword, tags.modifier], color: token("color.text.accent.purple") },
  { tag: [tags.string, tags.special(tags.string), tags.regexp], color: token("color.text.accent.green") },
  { tag: [tags.number, tags.bool, tags.null, tags.atom], color: token("color.text.accent.orange") },
  { tag: [tags.comment, tags.meta], color: token("color.text.subtlest"), fontStyle: "italic" },
  { tag: [tags.function(tags.variableName), tags.function(tags.propertyName), tags.definition(tags.variableName)], color: token("color.text.accent.blue") },
  { tag: [tags.typeName, tags.className, tags.tagName, tags.namespace], color: token("color.text.accent.teal") },
  { tag: [tags.propertyName, tags.attributeName], color: token("color.text.accent.magenta") },
  { tag: tags.heading, fontWeight: "bold" },
  { tag: tags.strong, fontWeight: "bold" },
  { tag: tags.emphasis, fontStyle: "italic" },
  { tag: [tags.link, tags.url], color: token("color.link") },
]));

type Props = {
  name: string; // the name of the file; it chooses the language
  text: string; // the text that the editor must show
  original: string | null; // with a text here, the editor marks each difference between this text and its own
  readOnly?: boolean;
  onChange: (text: string) => void;
  onSave: () => void; // Ctrl+S or Cmd+S
};

export default function Editor(props: Props) {
  const place = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView>();
  // The editor is made one time. It calls the newest functions of the page through this reference.
  const latest = useRef(props);
  latest.current = props;
  const language = useRef(new Compartment()).current;
  const changes = useRef(new Compartment()).current;

  useEffect(() => {
    view.current = new EditorView({
      parent: place.current!,
      state: EditorState.create({
        doc: props.text,
        extensions: [
          basicSetup,
          look,
          colours,
          language.of([]),
          changes.of([]),
          EditorState.readOnly.of(!!props.readOnly),
          // The lines of a Markdown file are long sentences, so they wrap.
          /\.(md|txt)$/i.test(props.name) ? EditorView.lineWrapping : [],
          keymap.of([indentWithTab, { key: "Mod-s", run: () => (latest.current.onSave(), true) }]),
          EditorView.updateListener.of((update) => {
            if (update.docChanged) latest.current.onChange(update.state.doc.toString());
          }),
        ],
      }),
    });
    // The language loads as a separate file. A file name with no known language stays plain text.
    LanguageDescription.matchFilename(languages, props.name)?.load()
      .then((support) => view.current?.dispatch({ effects: language.reconfigure(support) }))
      .catch(console.error);
    return () => view.current?.destroy();
  }, []);

  // A text from outside, for example after "Discard" or when an agent changed the file, replaces the text.
  useEffect(() => {
    const now = view.current!.state.doc;
    if (props.text !== now.toString()) view.current!.dispatch({ changes: { from: 0, to: now.length, insert: props.text } });
  }, [props.text]);

  useEffect(() => {
    view.current!.dispatch({
      effects: changes.reconfigure(props.original === null ? [] : unifiedMergeView({
        original: props.original,
        mergeControls: false,
        // A file of a commit hides its long parts with no change, so the reader sees the changes at once.
        collapseUnchanged: props.readOnly ? { margin: 3, minSize: 6 } : undefined,
      })),
    });
  }, [props.original]);

  return <div ref={place} style={{ height: "100%", minHeight: 0 }} />;
}
