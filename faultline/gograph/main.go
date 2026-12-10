// gograph prints the static structure of a Go module as JSON: every
// function and method, the file and line range it lives in, and who calls
// or references whom. faultline loads this into Relate.
//
// It uses go/types, so calls are resolved precisely: s.db.Get(k) becomes
// "(*example.com/m/internal/store.DB).Get", not just "Get".
//
// Usage: go run . /path/to/module
package main

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
)

type Func struct {
	ID    string `json:"id"`
	Pkg   string `json:"pkg"`
	Name  string `json:"name"`
	Recv  string `json:"recv,omitempty"`
	File  string `json:"file"`
	Start int    `json:"start"`
	End   int    `json:"end"`
	Test  bool   `json:"test"`
}

type Edge struct {
	From string `json:"from"`
	To   string `json:"to"`
	Kind string `json:"kind"` // call | ref
}

type VarUse struct {
	Func  string `json:"func"`
	Var   string `json:"var"`
	Write bool   `json:"write"`
}

type Output struct {
	Module   string   `json:"module"`
	Root     string   `json:"root"`
	Packages []string `json:"packages"`
	Funcs    []Func   `json:"funcs"`
	Edges    []Edge   `json:"edges"`
	VarUses  []VarUse `json:"var_uses"`
	Errors   []string `json:"errors,omitempty"`
}

type listedPkg struct {
	ImportPath   string
	Dir          string
	GoFiles      []string
	TestGoFiles  []string
	XTestGoFiles []string
	Module       *struct{ Path, Dir string }
}

func main() {
	root := "."
	if len(os.Args) > 1 {
		root = os.Args[1]
	}
	root, _ = filepath.Abs(root)
	out, err := run(root)
	if err != nil {
		fmt.Fprintln(os.Stderr, "gograph:", err)
		os.Exit(1)
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", " ")
	enc.Encode(out)
}

func run(root string) (*Output, error) {
	// The source importer resolves imports through go/build, which finds
	// go.mod from the working directory: run inside the target module.
	if err := os.Chdir(root); err != nil {
		return nil, err
	}
	cmd := exec.Command("go", "list", "-json", "./...")
	cmd.Dir = root
	cmd.Stderr = os.Stderr
	raw, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("go list: %w", err)
	}
	var pkgs []listedPkg
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	for dec.More() {
		var p listedPkg
		if err := dec.Decode(&p); err != nil {
			return nil, err
		}
		pkgs = append(pkgs, p)
	}
	out := &Output{Root: root, Packages: []string{}, Funcs: []Func{}, Edges: []Edge{}, VarUses: []VarUse{}}
	if len(pkgs) > 0 && pkgs[0].Module != nil {
		out.Module = pkgs[0].Module.Path
	}

	fset := token.NewFileSet()
	imp := importer.ForCompiler(fset, "source", nil)
	seenEdge := map[Edge]bool{}
	seenUse := map[VarUse]bool{}

	for _, p := range pkgs {
		out.Packages = append(out.Packages, p.ImportPath)
		// Internal test files share the package, so type-check them together.
		var files []*ast.File
		for _, name := range append(append([]string{}, p.GoFiles...), p.TestGoFiles...) {
			f, err := parser.ParseFile(fset, filepath.Join(p.Dir, name), nil, parser.ParseComments)
			if err != nil {
				out.Errors = append(out.Errors, err.Error())
				continue
			}
			files = append(files, f)
		}
		info := &types.Info{
			Defs: map[*ast.Ident]types.Object{},
			Uses: map[*ast.Ident]types.Object{},
		}
		conf := types.Config{Importer: imp, Error: func(err error) { out.Errors = append(out.Errors, err.Error()) }}
		pkg, _ := conf.Check(p.ImportPath, fset, files, info)
		if pkg == nil {
			continue
		}

		for _, f := range files {
			rel, _ := filepath.Rel(root, fset.Position(f.Pos()).Filename)
			isTestFile := strings.HasSuffix(rel, "_test.go")
			for _, decl := range f.Decls {
				fd, ok := decl.(*ast.FuncDecl)
				if !ok || fd.Body == nil {
					continue
				}
				obj, _ := info.Defs[fd.Name].(*types.Func)
				if obj == nil {
					continue
				}
				id := funcID(obj, fd, fset)
				fn := Func{
					ID:    id,
					Pkg:   p.ImportPath,
					Name:  fd.Name.Name,
					File:  filepath.ToSlash(rel),
					Start: fset.Position(fd.Pos()).Line,
					End:   fset.Position(fd.End()).Line,
					Test:  isTestFile && strings.HasPrefix(fd.Name.Name, "Test") && fd.Recv == nil,
				}
				if fd.Recv != nil && len(fd.Recv.List) > 0 {
					fn.Recv = types.ExprString(fd.Recv.List[0].Type)
				}
				out.Funcs = append(out.Funcs, fn)
				collect(id, fd.Body, info, seenEdge, seenUse, out)
			}
		}
	}
	sort.Slice(out.Edges, func(i, j int) bool {
		if out.Edges[i].From != out.Edges[j].From {
			return out.Edges[i].From < out.Edges[j].From
		}
		return out.Edges[i].To < out.Edges[j].To
	})
	return out, nil
}

// funcID gives init functions a unique name: a package may have several.
func funcID(obj *types.Func, fd *ast.FuncDecl, fset *token.FileSet) string {
	if fd.Name.Name == "init" && fd.Recv == nil {
		pos := fset.Position(fd.Pos())
		return fmt.Sprintf("%s.init@%s:%d", obj.Pkg().Path(), filepath.Base(pos.Filename), pos.Line)
	}
	return obj.FullName()
}

// collect records calls, function references and package-level variable
// reads/writes inside one function body (closures count as the enclosing
// function).
func collect(from string, body *ast.BlockStmt, info *types.Info, seenEdge map[Edge]bool, seenUse map[VarUse]bool, out *Output) {
	called := map[*ast.Ident]bool{}
	written := map[*ast.Ident]bool{}
	ast.Inspect(body, func(n ast.Node) bool {
		switch x := n.(type) {
		case *ast.CallExpr:
			if id := calleeIdent(x.Fun); id != nil {
				called[id] = true
			}
		case *ast.AssignStmt:
			for _, lhs := range x.Lhs {
				if id := rootIdent(lhs); id != nil {
					written[id] = true
				}
			}
		case *ast.IncDecStmt:
			if id := rootIdent(x.X); id != nil {
				written[id] = true
			}
		}
		return true
	})
	ast.Inspect(body, func(n ast.Node) bool {
		id, ok := n.(*ast.Ident)
		if !ok {
			return true
		}
		switch obj := info.Uses[id].(type) {
		case *types.Func:
			if obj.Pkg() == nil {
				return true
			}
			kind := "ref"
			if called[id] {
				kind = "call"
			}
			e := Edge{From: from, To: obj.FullName(), Kind: kind}
			if !seenEdge[e] {
				seenEdge[e] = true
				out.Edges = append(out.Edges, e)
			}
		case *types.Var:
			// Package-level variables only: they are how Go code wires
			// handlers into tables that are dispatched dynamically.
			if obj.Pkg() == nil || obj.Parent() != obj.Pkg().Scope() {
				return true
			}
			u := VarUse{Func: from, Var: obj.Pkg().Path() + "." + obj.Name(), Write: written[id]}
			if !seenUse[u] {
				seenUse[u] = true
				out.VarUses = append(out.VarUses, u)
			}
		}
		return true
	})
}

func calleeIdent(e ast.Expr) *ast.Ident {
	switch x := e.(type) {
	case *ast.Ident:
		return x
	case *ast.SelectorExpr:
		return x.Sel
	case *ast.IndexExpr: // generic instantiation f[T](...)
		return calleeIdent(x.X)
	case *ast.ParenExpr:
		return calleeIdent(x.X)
	}
	return nil
}

// rootIdent finds the variable an assignment target writes to:
// commands[name] = ... writes "commands".
func rootIdent(e ast.Expr) *ast.Ident {
	for {
		switch x := e.(type) {
		case *ast.Ident:
			return x
		case *ast.IndexExpr:
			e = x.X
		case *ast.SelectorExpr:
			e = x.X
		case *ast.StarExpr:
			e = x.X
		case *ast.ParenExpr:
			e = x.X
		default:
			return nil
		}
	}
}
