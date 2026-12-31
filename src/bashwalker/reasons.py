"""Why a tree is untrusted: every reason ``Walk.untrusted`` can hold, one constant each.

Callers and their users see these texts, so they don't change without a note in the
release. A new one needs a line in ``REASON_LINES`` of ``tests/test_core.py``.
"""

# The parse
SYNTAX_ERROR = "syntax error"
MISSING_TOKEN = "missing token"
TEXT_NOT_IN_TREE = "text the parser left out of the tree"
BACKSLASH_NEWLINE = "backslash-newline"
UNREMOVED = "backslash-newline the walker could not remove"
WORD_ACROSS_WHITESPACE = "word the parser read across whitespace"
DOLLAR_JOINED = "lone `$` the parser joined to the word after it"
OPERATOR_ARGUMENT = "argument after == or =~ the parser read as a regex, past where bash ends it"
COMMAND_ACROSS_LINES = "command the parser continued across a line break"
REDIRECT_ACROSS_LINES = "redirect the parser continued across a line break"
CONSTRUCT_WORD_SPLIT = "construct word the parser split where bash does not"
EXTGLOB = "extglob pattern"
BANG_AFTER_PIPE = "`!` after a pipe"

# Here-docs
HEREDOC_DELIMITER = "here-doc delimiter is not a plain or fully quoted word"
HEREDOC_DASH = "here-doc with <<-"
HEREDOCS_ON_ONE_LINE = "more than one here-doc on one line"
HEREDOC_UNPLACED = "here-doc the parser did not place"
HEREDOC_BODY_MISPLACED = "here-doc body the parser did not place where bash reads it"
HEREDOC_END = "here-doc delimiter line bash does not end the body on"
HEREDOC_ARGUMENT_SPLIT = "here-doc argument the parser split where bash does not"
HEREDOC_BACKTICK = "backtick in an unquoted here-doc body"

# Backticks and expansions
BACKTICK_NESTED = "backtick substitution nested in a backtick substitution"
BACKTICK_BACKSLASH = "backslash bash removes in a backtick substitution before parsing it"
BACKTICKS_MERGED = "backtick substitutions the parser merged into one"
UNREAD_EXPANSION = "expansion in text the parser did not read"
UNREAD_DEFAULT = "${name:=word} the parser did not read as an expansion"
KEPT_QUOTES = "single quotes in a double-quoted ${name:-word}, which bash expands"
BRACE_SUBSTITUTION = "bash 5.3 ${ } substitution"
PROMPT_EXPANSION = "${…@P} prompt expansion, which runs the value's substitutions"

# Arithmetic, and text bash may evaluate
UNPROVEN_ARITHMETIC = "arithmetic on a value the walker cannot prove is a number"
QUOTED_SUBSCRIPT = "quoted text holding a subscript with a substitution bash may evaluate"
QUOTED_ARITHMETIC = "quoted text in an arithmetic context holding a substitution"
ASSIGNED_SUBSTITUTION = "assigned text holding a substitution bash may evaluate"
DECLARATION_SUBSCRIPT = "declaration operand with a subscript bash evaluates"
UNSET_SUBSCRIPT = "unset operand with a subscript bash evaluates"

# `[ ]` and `[[ ]]`
BRACKET_REDIRECT = "'<' or '>' inside [ ], which bash reads as a redirection"
BRACKET_JOINED = "word joined to the [ or ] of a [ ] test"
BRACKET_OPERATOR = "operator inside [ ], which bash reads as ending the command"
BRACKET_UNSPLIT = "[ … ] test the walker cannot split into words"
TEST_CLOSE_INSIDE_WORD = "[[ ]] test with a ]] that does not end a word"
TEST_UNSPLIT = "[[ ]] test the walker cannot split into words"
TEST_SYNTAX = "[[ ]] test bash does not parse as the walker reads it"
COMPARISON_SIDE_UNSPLIT = "[[ ]] comparison side the walker cannot split"
COMPARISON_NO_RIGHT_SIDE = "[[ ]] comparison with no word on its right"

# Assignments
ASSIGNMENT_NAME = "assignment to a name that is not a bash identifier"
INDIRECT_ASSIGNMENT = "${!name:=word}, which assigns a variable the walker cannot name"
ASSIGNMENT_AFTER_DESCRIPTOR = "assignment after a descriptor the parser took for the command"
ASSIGNMENT_AFTER_TIME = "assignment after time, which the walker does not record"

# Redirects
DESCRIPTOR_IS_TARGET = "redirect descriptor that is the target of the one before"
DESCRIPTOR_IS_WORD = "redirect descriptor bash reads as a word"
DESCRIPTOR_AFTER_ESCAPE = "redirect descriptor after an escaped metacharacter"
REDIRECT_OPERAND_SPLIT = "redirect operand the parser split where bash does not"
WORD_AFTER_CLOSE = "word after a redirect close, which has no target"
REDIRECT_TARGET_END = "redirect target the parser ends where bash does not"
REDIRECT_TARGET_START = "redirect target the parser starts where bash does not"
WORDS_WITHOUT_COMMAND = "words after a redirect target with no command to take them"

# What a command is
COMMAND_NAME_SPLIT = "command name the parser took from the word before it"
EMPTY_BRACES = "{}, which bash reads as a word and the parser as an empty group"
BANG_JOINED = "`!` joined to the word after it, which bash reads as one word"
RESERVED_WORD_COMMAND = "reserved word the parser took for a command name"
CLOSE_AS_COMMAND = "]] as a command name, a reserved word in bash"
COPROC = "coproc, whose command runs in a subshell the walker does not model"
PREFIX_OPTION = "command or builtin prefix with an option the walker cannot read"

# Commands and variables that change what the rest of the line does
CODE_VARIABLE_SET = "a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set"
READING_OPTION_SET = "a shell option that changes how bash reads the line is set"
XTRACEFD_SET = "BASH_XTRACEFD, which can close the shell's stdin, is set"
UNSEEN_CODE = "shell code the walker does not see may change how bash reads the line"
NAMEREF = "nameref, which may alias a variable bash runs as code"
ALIAS = "alias definition, which changes how later lines are read"
HASH_PATH = "hash -p, which changes what a command name runs"
ENABLE = "enable with a builtin name, which changes what a command name runs"
