import ast


def generated_wake(script: str) -> tuple[int, str] | None:
    try:
        module = ast.parse(script)
    except (SyntaxError, ValueError, RecursionError):
        return None
    match module.body:
        case [
            ast.Import(names=[ast.alias(name="meiva", asname=None)]),
            ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(
                        value=ast.Attribute(value=ast.Name(id="meiva"), attr="agents"),
                        attr="send_message",
                    ),
                    args=[ast.Constant(value=alias), ast.Constant(value=content)],
                    keywords=[],
                )
            ),
        ] if type(alias) is int and alias > 0 and isinstance(content, str):
            return alias, content
        case _:
            return None
